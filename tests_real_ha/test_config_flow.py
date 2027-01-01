"""Config-flow acceptance tests driven through Home Assistant's real flow managers."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from openai import AuthenticationError
import pytest
import voluptuous as vol
import yaml

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.extended_openai_conversation_responses.agent_config import (
    agent_config_defaults,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_ADVANCED_OPTIONS,
    CONF_API_MODE,
    CONF_API_PROVIDER,
    CONF_API_VERSION,
    CONF_BASE_URL,
    CONF_CHAT_MODEL,
    CONF_MAX_TOKENS,
    CONF_ORGANIZATION,
    CONF_REASONING_EFFORT,
    CONF_SHORTEN_TOOL_CALL_ID,
    CONF_SKIP_AUTHENTICATION,
    CONF_SKILLS,
    CONF_TEMPERATURE,
    CONF_TOP_P,
    CONF_WEB_SEARCH,
    CONFIG_ENTRY_VERSION,
    DEFAULT_AI_TASK_OPTIONS,
    DEFAULT_API_MODE,
    DEFAULT_CHAT_MODEL,
    DEFAULT_CONF_BASE_URL,
    DOMAIN,
)

CONFIG_FLOW_MODULE = (
    "custom_components.extended_openai_conversation_responses.config_flow"
)


def _suggested_values(schema):
    return {
        str(key): key.description["suggested_value"]
        for key in schema.schema
        if key.description and "suggested_value" in key.description
    }


@pytest.mark.parametrize("prefix", ["/llm/v1", "/home/assist-models"])
async def test_openai_flow_creates_an_apim_unified_model_connection(hass, monkeypatch, prefix):
    from custom_components.extended_openai_conversation_responses import helpers

    endpoint = f"https://gateway.azure-api.net{prefix}?tenant=kitchen"
    sent = []

    def respond(request):
        sent.append(request)
        assert request.url.params.get("tenant") == "kitchen"
        assert request.headers["Authorization"] == "Bearer test-key"
        assert "api-version" not in request.url.params
        if request.method == "GET":
            assert request.url.path == f"{prefix}/models"
            return httpx.Response(200, json={"object": "list", "data": []})
        assert request.url.path == f"{prefix}/chat/completions"
        return httpx.Response(
            200,
            json={"object": "chat.completion", "id": "chat-1", "choices": []},
        )

    monkeypatch.delenv("OPENAI_API_VERSION", raising=False)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        first = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        flow_id = first["flow_id"]
        await hass.config_entries.flow.async_configure(
            flow_id, {CONF_API_PROVIDER: "openai"}
        )
        advanced = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_API_KEY: "test-key", "advanced_provider_settings": True}
        )
        assert advanced["step_id"] == "openai_advanced"
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_BASE_URL: endpoint}
        )
        assert result["step_id"] == "compatible_credentials"
        assert not sent
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_API_KEY: "test-key"}
        )
        assert result["step_id"] == "setup_model"
        result = await hass.config_entries.flow.async_configure(
            flow_id, {CONF_CHAT_MODEL: "home-model"}
        )
        assert result["step_id"] == "setup_review"
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"decision": "save"}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        entry = result["result"]
        assert entry.state is ConfigEntryState.LOADED
        assert entry.data[CONF_API_PROVIDER] == "openai"
        assert entry.data[CONF_BASE_URL] == endpoint
        assert not helpers.is_native_openai_connection(entry.data)
        await entry.runtime_data.chat.completions.create(model="home-model", messages=[])

    assert any(request.method == "GET" for request in sent)
    assert sent[-1].method == "POST"


async def test_explicit_apim_edit_keeps_legacy_route_until_changed(hass, monkeypatch):
    from custom_components.extended_openai_conversation_responses import helpers
    from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry

    endpoint = "https://gateway.azure-api.net/home/models-team"
    version = "2024-10-21"
    entry = _make_entry(
        include_ai_task=False, base_url=endpoint,
        data={CONF_API_PROVIDER: "openai", CONF_API_VERSION: version, CONF_SKIP_AUTHENTICATION: False},
    )
    sent = []

    def respond(request):
        sent.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"object": "list", "data": []})
        return httpx.Response(200, json={"object": "chat.completion", "id": "chat-1", "choices": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        await _setup_entry(hass, entry)
        assert helpers.entry_api_provider(entry) == "azure"
        await entry.runtime_data.chat.completions.create(model="legacy-deployment", messages=[])
        legacy = sent[-1]
        assert legacy.url.path == "/home/models-team/openai/deployments/legacy-deployment/chat/completions"
        assert legacy.url.params["api-version"] == version
        assert legacy.headers["api-key"] == entry.data[CONF_API_KEY]

        for provider in ("openai", "azure"):
            await hass.services.async_call(
                DOMAIN, "change_config",
                {"config_entry": entry.entry_id, CONF_API_PROVIDER: provider},
                blocking=True,
            )
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.LOADED
            assert helpers.entry_api_provider(entry) == provider
            await entry.runtime_data.chat.completions.create(model="new-model", messages=[])
            changed = sent[-1]
            if provider == "openai":
                assert changed.url.path == "/home/models-team/chat/completions"
                assert changed.headers["authorization"] == f"Bearer {entry.data[CONF_API_KEY]}"
                assert "api-version" not in changed.url.params
                assert "api-key" not in changed.headers
            else:
                assert changed.url.path == "/home/models-team/openai/deployments/new-model/chat/completions"
                assert changed.headers["api-key"] == entry.data[CONF_API_KEY]
                assert changed.url.params["api-version"] == version


@pytest.mark.parametrize("provider,step,submitted,corrected", [
    ("azure", "azure_credentials",
     {CONF_API_KEY: "bad", CONF_BASE_URL: "https://azure.example/", CONF_API_VERSION: "2026-01-01", CONF_SKIP_AUTHENTICATION: False},
     {CONF_API_KEY: "fixed", CONF_BASE_URL: "https://azure.example/", CONF_API_VERSION: "2026-01-01", CONF_SKIP_AUTHENTICATION: True}),
    ("openai", "openai_credentials",
     {CONF_API_KEY: "bad", "advanced_provider_settings": False},
     {CONF_API_KEY: "fixed", "advanced_provider_settings": False}),
    ("openai", "openai_advanced",
     {CONF_API_KEY: "bad", CONF_BASE_URL: "https://compatible.example/v1", CONF_ORGANIZATION: "org", CONF_SKIP_AUTHENTICATION: True},
     {CONF_API_KEY: "fixed", CONF_BASE_URL: "https://compatible.example/v1", CONF_ORGANIZATION: "org", CONF_SKIP_AUTHENTICATION: False}),
    ("openai", "openai_advanced",
     {CONF_API_KEY: "bad", CONF_BASE_URL: DEFAULT_CONF_BASE_URL, CONF_ORGANIZATION: "org", CONF_SKIP_AUTHENTICATION: False},
     {CONF_API_KEY: "fixed", CONF_BASE_URL: DEFAULT_CONF_BASE_URL, CONF_ORGANIZATION: "", CONF_SKIP_AUTHENTICATION: True}),
    ("openai", "openai_advanced",
     {CONF_API_KEY: "bad", CONF_BASE_URL: "https://compatible.example/v1", CONF_ORGANIZATION: "org", CONF_SKIP_AUTHENTICATION: True},
     {CONF_API_KEY: "fixed", CONF_SKIP_AUTHENTICATION: False}),
    ("openai", "openai_advanced",
     {CONF_API_KEY: "bad", CONF_BASE_URL: "https://compatible.example/v1", CONF_ORGANIZATION: "org", CONF_SKIP_AUTHENTICATION: True},
     {CONF_SKIP_AUTHENTICATION: False}),
])
async def test_provider_retry_suggests_original_display_values_without_persisting_failures(
    hass: HomeAssistant, provider, step, submitted, corrected,
):
    from custom_components.extended_openai_conversation_responses import config_flow

    schemas = [config_flow.STEP_OPENAI_CREDENTIALS_SCHEMA, config_flow.STEP_OPENAI_ADVANCED_SCHEMA, config_flow.STEP_AZURE_CREDENTIALS_SCHEMA]
    assert all(_suggested_values(schema) == {} for schema in schemas)
    authenticate = AsyncMock(side_effect=[_authentication_error(), object()])
    with patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", authenticate):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        flow_id = result["flow_id"]
        result = await hass.config_entries.flow.async_configure(flow_id, {CONF_NAME: "Retry", CONF_API_PROVIDER: provider})
        if step == "openai_advanced":
            result = await hass.config_entries.flow.async_configure(flow_id, {CONF_API_KEY: "initial", "advanced_provider_settings": True})
        placeholders = result.get("description_placeholders")
        result = await hass.config_entries.flow.async_configure(flow_id, dict(submitted))
        assert result["step_id"] == step
        assert result["errors"] == {"base": "invalid_auth"}
        # The credentials form consumes its advanced switch before validation;
        # False remains its declared default. All provider fields are suggested.
        expected = {key: value for key, value in submitted.items() if key != "advanced_provider_settings"}
        assert _suggested_values(result["data_schema"]) == expected
        assert result.get("description_placeholders") == placeholders
        assert all(_suggested_values(schema) == {} for schema in schemas)

        independent = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        independent = await hass.config_entries.flow.async_configure(independent["flow_id"], {CONF_NAME: "Independent", CONF_API_PROVIDER: provider})
        assert _suggested_values(independent["data_schema"]) == {}

        result = await hass.config_entries.flow.async_configure(flow_id, dict(corrected))
        if provider == "azure" or corrected.get(CONF_BASE_URL) == "https://compatible.example/v1":
            assert result["step_id"] == "setup_model"
            field = "deployment" if provider == "azure" else CONF_CHAT_MODEL
            result = await hass.config_entries.flow.async_configure(flow_id, {field: "test-model"})
            assert result["step_id"] == "setup_review"
            result = await hass.config_entries.flow.async_configure(flow_id, {"decision": "save"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_API_KEY] == corrected.get(CONF_API_KEY, "initial")
    for key in (CONF_API_VERSION, CONF_ORGANIZATION, CONF_SKIP_AUTHENTICATION):
        if key in corrected:
            assert result["data"][key] == corrected[key]
        elif key == CONF_ORGANIZATION:
            assert key not in result["data"]
    expected_url = corrected.get(CONF_BASE_URL) or None
    assert result["data"].get(CONF_BASE_URL) == expected_url
    assert (CONF_BASE_URL in result["data"]) is (expected_url is not None)
    assert authenticate.await_args.kwargs["base_url"] == expected_url
    assert authenticate.await_args.kwargs["skip_authentication"] is corrected.get(
        CONF_SKIP_AUTHENTICATION, False
    )
    assert config_flow.STEP_USER_DATA_SCHEMA.extra == vol.ALLOW_EXTRA


@pytest.mark.parametrize("submitted,corrected", [
    ({CONF_BASE_URL: DEFAULT_CONF_BASE_URL}, {CONF_BASE_URL: DEFAULT_CONF_BASE_URL}),
    ({CONF_BASE_URL: "https://compatible.example/v1", CONF_ORGANIZATION: "org", CONF_SKIP_AUTHENTICATION: True},
     {CONF_BASE_URL: "https://compatible.example/v1", CONF_ORGANIZATION: "new-org", CONF_SKIP_AUTHENTICATION: False}),
    ({CONF_BASE_URL: "https://compatible.example/v1", CONF_ORGANIZATION: "org", CONF_API_VERSION: "old", CONF_SKIP_AUTHENTICATION: True},
     {CONF_BASE_URL: "", CONF_ORGANIZATION: "", CONF_SKIP_AUTHENTICATION: False}),
    ({CONF_BASE_URL: "https://compatible.example/v1", CONF_ORGANIZATION: "org", CONF_API_VERSION: "old", CONF_SKIP_AUTHENTICATION: True}, {}),
    ({CONF_API_PROVIDER: "azure", CONF_BASE_URL: "https://unit.openai.azure.com/", CONF_API_VERSION: "2026-01-01"},
     {CONF_API_PROVIDER: "azure", CONF_BASE_URL: "https://unit.openai.azure.com/", CONF_API_VERSION: "2026-02-01"}),
    ({CONF_BASE_URL: "https://unit.openai.azure.com/", CONF_API_VERSION: "2026-01-01"},
     {CONF_BASE_URL: "https://unit.openai.azure.com/", CONF_API_VERSION: "2026-02-01"}),
], ids=["default-openai", "custom-openai", "clear-optional", "omit-optional", "azure", "inferred-azure"])
async def test_legacy_retry_renders_full_credentials_and_corrects_submission(
    hass: HomeAssistant, submitted, corrected,
):
    from custom_components.extended_openai_conversation_responses import config_flow

    schemas = (config_flow.STEP_USER_DATA_SCHEMA, config_flow.LEGACY_STEP_USER_DATA_SCHEMA)
    assert all(_suggested_values(schema) == {} for schema in schemas)
    submitted = {CONF_NAME: "Legacy retry", CONF_API_KEY: "bad", **submitted}
    corrected = {CONF_NAME: "Corrected", CONF_API_KEY: "fixed", **corrected}
    authenticate = AsyncMock(side_effect=[_authentication_error(), object()])
    with patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", authenticate):
        first = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        flow_id = first["flow_id"]
        assert {str(key) for key in first["data_schema"].schema} == {CONF_NAME, CONF_API_PROVIDER}
        retry = await hass.config_entries.flow.async_configure(flow_id, dict(submitted))
        assert retry["type"] is FlowResultType.FORM
        assert retry["step_id"] == "user"
        assert retry["errors"] == {"base": "invalid_auth"}
        assert {str(key) for key in retry["data_schema"].schema} == {str(key) for key in schemas[1].schema}
        assert _suggested_values(retry["data_schema"]) == schemas[1](dict(submitted))
        assert retry["data_schema"].extra == vol.ALLOW_EXTRA
        assert retry["data_schema"]({**corrected, "legacy_extra": True})["legacy_extra"] is True
        with pytest.raises(vol.Invalid):
            schemas[1]({**corrected, "legacy_extra": True})
        assert all(_suggested_values(schema) == {} for schema in schemas)
        independent = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        assert {str(key) for key in independent["data_schema"].schema} == {CONF_NAME, CONF_API_PROVIDER}
        assert _suggested_values(independent["data_schema"]) == {}
        result = await hass.config_entries.flow.async_configure(flow_id, dict(corrected))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_API_KEY] == "fixed"
    assert result["data"][CONF_NAME] == "Corrected"
    assert authenticate.await_count == 2
    for key in (CONF_ORGANIZATION, CONF_API_VERSION):
        if key in corrected:
            assert result["data"][key] == corrected[key]
        else:
            assert key not in result["data"]
    assert result["data"][CONF_SKIP_AUTHENTICATION] == corrected.get(CONF_SKIP_AUTHENTICATION, False)
    expected_url = corrected.get(CONF_BASE_URL) or None
    assert result["data"].get(CONF_BASE_URL) == expected_url
    assert (CONF_BASE_URL in result["data"]) is (expected_url is not None)
    assert authenticate.await_args.kwargs["base_url"] == expected_url
    expected_provider = "azure" if ".openai.azure.com" in corrected.get(CONF_BASE_URL, "") else "openai"
    assert authenticate.await_args.kwargs["api_provider"] == expected_provider


def _subentry(subentry_type: str, title: str, data: dict | None = None) -> dict:
    """Return storage-shaped subentry data for MockConfigEntry."""
    return {
        "data": data or {},
        "subentry_type": subentry_type,
        "title": title,
        "unique_id": None,
    }


def _make_entry(
    title: str = "Config Flow Acceptance",
    *,
    data: dict | None = None,
    conversation_data: dict | None = None,
    ai_task_data: dict | None = None,
) -> MockConfigEntry:
    """Create a current entry that can load without provider network access."""
    return MockConfigEntry(
        domain=DOMAIN,
        title=title,
        data=data
        or {
            CONF_API_KEY: "sk-config-flow-test",
            CONF_SKIP_AUTHENTICATION: True,
        },
        version=CONFIG_ENTRY_VERSION,
        subentries_data=[
            _subentry(
                "conversation",
                f"{title} Conversation",
                conversation_data if conversation_data is not None else agent_config_defaults(),
            ),
            _subentry(
                "ai_task_data",
                f"{title} AI Task",
                ai_task_data if ai_task_data is not None else dict(DEFAULT_AI_TASK_OPTIONS),
            ),
        ],
    )


async def _setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Load an entry through Home Assistant so subentry flows use real lifecycle state."""
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def _settle_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Wait for HA-triggered reload work after a subentry mutation."""
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize(
    "next_model,keeps_sampling", [("gpt-5-mini", False), ("gpt-4o", True)]
)
async def test_basic_ai_task_model_round_trip_cleans_incompatible_sampling(
    hass, next_model, keeps_sampling
):
    baseline = {
        **DEFAULT_AI_TASK_OPTIONS,
        CONF_CHAT_MODEL: "gpt-4.1",
        CONF_TEMPERATURE: 0.3,
        CONF_TOP_P: 0.7,
    }
    entry = _make_entry(ai_task_data=baseline)
    await _setup_entry(hass, entry)
    try:
        subentry_id = _subentry_id(entry, "ai_task_data")
        for model, should_keep in (
            ("gpt-4.1", True),
            (next_model, keeps_sampling),
            ("gpt-4.1", keeps_sampling),
        ):
            form = await entry.start_subentry_reconfigure_flow(hass, subentry_id)
            result = await hass.config_entries.subentries.async_configure(
                form["flow_id"], {CONF_CHAT_MODEL: model}
            )
            assert result["type"] is FlowResultType.ABORT
            assert result["reason"] == "reconfigure_successful"
            await _settle_entry(hass, entry)
            saved = entry.subentries[subentry_id].data
            assert saved[CONF_CHAT_MODEL] == model
            assert (CONF_TEMPERATURE in saved) == (CONF_TOP_P in saved) == should_keep
            if should_keep:
                assert (saved[CONF_TEMPERATURE], saved[CONF_TOP_P]) == (0.3, 0.7)
    finally:
        await _unload_entry(hass, entry)


@pytest.mark.parametrize(
    "advanced,concurrent_field",
    [
        (False, "temperature"),
        (False, "max_tokens"),
        (True, "temperature"),
        (True, "max_tokens"),
    ],
)
async def test_ai_task_concurrent_form_edits(hass, advanced, concurrent_field):
    """Any stale form keeps the draft visible and cannot overwrite a newer save."""
    original = {
        "chat_model": "gpt-4.1",
        "api_mode": "chat_completions",
        "max_tokens": 500,
        "temperature": 0.2,
    }
    entry = _make_entry(ai_task_data=original)
    await _setup_entry(hass, entry)
    try:
        task = _subentry_id(entry, "ai_task_data")
        form = await entry.start_subentry_reconfigure_flow(hass, task)
        submit = hass.config_entries.subentries.async_configure
        if advanced:
            step = await submit(
                form["flow_id"], {"advanced_options": True, "max_tokens": 500}
            )
            assert step["step_id"] == "advanced"
        current = dict(original)
        if concurrent_field == "temperature":
            current.pop("temperature")
        else:
            current["max_tokens"] = 900
        hass.config_entries.async_update_subentry(
            entry, entry.subentries[task], data=current
        )
        await _settle_entry(hass, entry)
        edits = {"temperature": 0.6} if advanced else {"max_tokens": 1371}
        for _ in range(2):
            result = await submit(form["flow_id"], edits)
            assert result["type"] is FlowResultType.FORM
            assert result["step_id"] == ("advanced" if advanced else "init")
            assert result["errors"] == {"base": "task_changed"}
            suggestions = _suggested_values(result["data_schema"])
            for key, value in edits.items():
                assert suggestions[key] == value
            await _settle_entry(hass, entry)
            assert dict(entry.subentries[task].data) == current
        hass.config_entries.subentries.async_abort(form["flow_id"])
        assert await hass.config_entries.async_reload(entry.entry_id)
        await _settle_entry(hass, entry)
        assert dict(entry.subentries[task].data) == current
    finally:
        await _unload_entry(hass, entry)


async def _unload_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Explicitly tear down an acceptance entry and its scheduled callbacks."""
    await hass.async_block_till_done()
    if entry.state is ConfigEntryState.LOADED:
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED


def _subentry_id(entry: MockConfigEntry, subentry_type: str) -> str:
    return next(
        subentry.subentry_id
        for subentry in entry.subentries.values()
        if subentry.subentry_type == subentry_type
    )


def _authentication_error() -> AuthenticationError:
    return AuthenticationError(
        "invalid",
        response=httpx.Response(
            401, request=httpx.Request("GET", "https://api.openai.com/v1/models")
        ),
        body=None,
    )


@pytest.mark.asyncio
async def test_user_flow_provider_error_can_be_corrected_without_restarting_flow(
    hass: HomeAssistant,
) -> None:
    """A failed submission stays recoverable and a corrected retry creates the entry."""
    # tests/test_config_flow_coverage.py owns the other provider-error mappings in the ordinary unit suite.
    # Real HA proves that a failed submission can reuse the same flow manager ID.
    authenticate = AsyncMock(side_effect=[_authentication_error(), object()])
    with patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", authenticate):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": SOURCE_USER}
        )
        flow_id = result["flow_id"]
        user_input = {
            CONF_NAME: "Retry Flow",
            CONF_API_KEY: "sk-retry-flow",
            CONF_BASE_URL: DEFAULT_CONF_BASE_URL,
            CONF_SKIP_AUTHENTICATION: True,
            CONF_API_PROVIDER: "openai",
        }

        result = await hass.config_entries.flow.async_configure(flow_id, dict(user_input))
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "user"
        assert result["errors"] == {"base": "invalid_auth"}

        result = await hass.config_entries.flow.async_configure(flow_id, dict(user_input))

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_API_KEY] == "sk-retry-flow"
    assert result["data"][CONF_SKIP_AUTHENTICATION] is True
    assert authenticate.await_count == 2


@pytest.mark.asyncio
async def test_reauth_error_retry_preserves_provider_settings(
    hass: HomeAssistant,
) -> None:
    """Drive reauthentication through HA and preserve all non-credential settings."""
    original_data = {
        CONF_API_KEY: "expired",
        CONF_API_PROVIDER: "azure",
        CONF_BASE_URL: "https://example.openai.azure.com",
        CONF_API_VERSION: "2025-01-01-preview",
        CONF_ORGANIZATION: "org-id",
        CONF_SKIP_AUTHENTICATION: False,
    }
    entry = _make_entry(data=original_data)
    entry.add_to_hass(hass)

    authenticate = AsyncMock(side_effect=[_authentication_error(), object()])
    # The flow owns requesting reload. Its activation belongs to separate native
    # lifecycle tests; starting a real Azure entry here would outlive this probe.
    with (
        patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", authenticate),
        patch.object(
            hass.config_entries, "async_reload", AsyncMock(return_value=True)
        ) as reload,
    ):
        result = await entry.start_reauth_flow(hass)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "reauth_confirm"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: "replacement"}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "invalid_auth"}
        assert dict(entry.data) == original_data

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: "replacement"}
        )

    reload.assert_awaited_once_with(entry.entry_id)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_API_KEY] == "replacement"
    for key in (
        CONF_API_PROVIDER,
        CONF_BASE_URL,
        CONF_API_VERSION,
        CONF_ORGANIZATION,
        CONF_SKIP_AUTHENTICATION,
    ):
        assert entry.data[key] == original_data[key]


@pytest.mark.asyncio
async def test_reauth_does_not_overwrite_concurrent_provider_edit(
    hass: HomeAssistant,
) -> None:
    """A provider-setting edit during credential validation must win over stale reauth."""
    entry = _make_entry(
        data={
            CONF_API_KEY: "expired",
            CONF_API_PROVIDER: "openai",
            CONF_ORGANIZATION: "before",
            CONF_SKIP_AUTHENTICATION: True,
        }
    )
    entry.add_to_hass(hass)

    async def validate_and_change_config(_hass: HomeAssistant, _data: dict) -> None:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_ORGANIZATION: "changed-concurrently"},
        )
        await hass.async_block_till_done()

    with patch(f"{CONFIG_FLOW_MODULE}.validate_input", validate_and_change_config):
        result = await entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: "replacement"}
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "config_changed"}
    assert entry.data[CONF_API_KEY] == "expired"
    assert entry.data[CONF_ORGANIZATION] == "changed-concurrently"


@pytest.mark.asyncio
async def test_conversation_subentry_add_uses_real_subentry_manager(
    hass: HomeAssistant,
) -> None:
    """Add a conversation agent through HA and seed currently available skills."""
    entry = _make_entry()
    await _setup_entry(hass, entry)
    try:
        existing_ids = set(entry.subentries)
        fake_skill = SimpleNamespace(name="weather", description="Weather skill")
        fake_manager = SimpleNamespace(get_all_skills=lambda: [fake_skill])
        with patch(
            f"{CONFIG_FLOW_MODULE}.SkillManager.async_get_instance",
            AsyncMock(return_value=fake_manager),
        ):
            result = await hass.config_entries.subentries.async_init(
                (entry.entry_id, "conversation"), context={"source": SOURCE_USER}
            )
            assert result["type"] is FlowResultType.FORM
            assert result["step_id"] == "init"

            result = await hass.config_entries.subentries.async_configure(
                result["flow_id"], {CONF_NAME: "Second Agent"}
            )

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == "Second Agent"
        await _settle_entry(hass, entry)
        new_ids = set(entry.subentries) - existing_ids
        assert len(new_ids) == 1
        created = entry.subentries[new_ids.pop()]
        assert created.subentry_type == "conversation"
        assert created.data[CONF_SKILLS] == ["weather"]
        assert yaml.safe_load(created.data["functions"])[0]["action_timing"] is True
        assert created.data["response_verbosity"] == "default"
    finally:
        await _unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_conversation_subentry_flow_aborts_when_parent_not_loaded(
    hass: HomeAssistant,
) -> None:
    """Do not let a lifecycle form create an agent on an inactive parent entry."""
    entry = _make_entry()
    entry.add_to_hass(hass)

    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "conversation"), context={"source": SOURCE_USER}
    )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "entry_not_loaded"


@pytest.mark.asyncio
async def test_conversation_subentry_reconfigure_is_panel_only_and_non_destructive(
    hass: HomeAssistant,
) -> None:
    """Opening native reconfigure must tolerate legacy data and never rewrite it."""
    legacy_data = {**agent_config_defaults(), "functions": "legacy-custom-value"}
    entry = _make_entry(conversation_data=legacy_data)
    await _setup_entry(hass, entry)
    try:
        conversation_id = _subentry_id(entry, "conversation")
        result = await entry.start_subentry_reconfigure_flow(hass, conversation_id)
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "init"

        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"], {"management_panel": "ignored"}
        )

        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "agent_configuration_managed_in_panel"
        assert entry.subentries[conversation_id].data == legacy_data
    finally:
        await _unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_ai_task_subentry_add_basic_path(hass: HomeAssistant) -> None:
    """Create a basic AI Task subentry through HA's subentry manager."""
    entry = _make_entry()
    await _setup_entry(hass, entry)
    try:
        existing_ids = set(entry.subentries)
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, "ai_task_data"), context={"source": SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "init"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                CONF_NAME: "Basic Task",
                CONF_CHAT_MODEL: DEFAULT_CHAT_MODEL,
                CONF_API_MODE: DEFAULT_API_MODE,
                CONF_MAX_TOKENS: 500,
                CONF_WEB_SEARCH: False,
                CONF_ADVANCED_OPTIONS: False,
            },
        )

        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == "Basic Task"
        assert CONF_NAME not in result["data"]
        assert result["data"][CONF_MAX_TOKENS] == 500
        await _settle_entry(hass, entry)
        new_ids = set(entry.subentries) - existing_ids
        assert len(new_ids) == 1
        assert entry.subentries[new_ids.pop()].data[CONF_MAX_TOKENS] == 500
    finally:
        await _unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_ai_task_subentry_add_advanced_path(hass: HomeAssistant) -> None:
    """Create an AI Task through HA's two-step advanced flow."""
    entry = _make_entry()
    await _setup_entry(hass, entry)
    try:
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, "ai_task_data"), context={"source": SOURCE_USER}
        )
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                CONF_NAME: "Advanced Task",
                CONF_CHAT_MODEL: "gpt-4o",
                CONF_API_MODE: DEFAULT_API_MODE,
                CONF_MAX_TOKENS: 750,
                CONF_WEB_SEARCH: False,
                CONF_ADVANCED_OPTIONS: True,
            },
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "advanced"
        schema_keys = {str(key) for key in result["data_schema"].schema}
        assert CONF_TOP_P in schema_keys
        assert CONF_TEMPERATURE in schema_keys
        assert CONF_SHORTEN_TOOL_CALL_ID in schema_keys

        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                CONF_TOP_P: 0.8,
                CONF_TEMPERATURE: 0.3,
                CONF_SHORTEN_TOOL_CALL_ID: True,
            },
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["title"] == "Advanced Task"
        assert result["data"][CONF_CHAT_MODEL] == "gpt-4o"
        assert result["data"][CONF_MAX_TOKENS] == 750
        assert result["data"][CONF_TOP_P] == 0.8
        assert result["data"][CONF_TEMPERATURE] == 0.3
        assert result["data"][CONF_SHORTEN_TOOL_CALL_ID] is True
        await _settle_entry(hass, entry)
    finally:
        await _unload_entry(hass, entry)


async def test_ai_task_advanced_reasoning_efforts_follow_chat_completions(hass):
    entry = _make_entry()
    await _setup_entry(hass, entry)
    try:
        first = await hass.config_entries.subentries.async_init(
            (entry.entry_id, "ai_task_data"), context={"source": SOURCE_USER}
        )
        advanced = await hass.config_entries.subentries.async_configure(
            first["flow_id"],
            {
                CONF_NAME: "Chat Task",
                CONF_CHAT_MODEL: "gpt-6.1-terra",
                CONF_API_MODE: "chat_completions",
                CONF_ADVANCED_OPTIONS: True,
            },
        )
        assert advanced["step_id"] == "advanced"
        schema = advanced["data_schema"]
        selector = next(
            value for key, value in schema.schema.items()
            if str(key) == CONF_REASONING_EFFORT
        )
        options = {option["value"] for option in selector.config["options"]}
        assert "xhigh" in options
        assert "max" not in options
        assert _suggested_values(schema)[CONF_REASONING_EFFORT] in options
        result = await hass.config_entries.subentries.async_configure(
            first["flow_id"], {CONF_REASONING_EFFORT: "xhigh"}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
    finally:
        await _unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_ai_task_reconfigure_basic_updates_real_subentry(
    hass: HomeAssistant,
) -> None:
    """Reconfigure an existing AI Task through HA's direct-save path."""
    entry = _make_entry()
    await _setup_entry(hass, entry)
    try:
        ai_task_id = _subentry_id(entry, "ai_task_data")
        result = await entry.start_subentry_reconfigure_flow(hass, ai_task_id)
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                CONF_CHAT_MODEL: "gpt-4o",
                CONF_API_MODE: DEFAULT_API_MODE,
                CONF_MAX_TOKENS: 900,
                CONF_WEB_SEARCH: False,
                CONF_ADVANCED_OPTIONS: False,
            },
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reconfigure_successful"
        await _settle_entry(hass, entry)
        assert entry.subentries[ai_task_id].data[CONF_MAX_TOKENS] == 900
    finally:
        await _unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_ai_task_reconfigure_advanced_updates_real_subentry(
    hass: HomeAssistant,
) -> None:
    """Reconfigure an existing AI Task through HA's advanced two-step path."""
    entry = _make_entry(
        ai_task_data={
            **DEFAULT_AI_TASK_OPTIONS,
            CONF_CHAT_MODEL: "gpt-4o",
            CONF_MAX_TOKENS: 900,
        }
    )
    await _setup_entry(hass, entry)
    try:
        ai_task_id = _subentry_id(entry, "ai_task_data")
        result = await entry.start_subentry_reconfigure_flow(hass, ai_task_id)
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                CONF_CHAT_MODEL: "gpt-4o",
                CONF_API_MODE: DEFAULT_API_MODE,
                CONF_MAX_TOKENS: 1000,
                CONF_WEB_SEARCH: True,
                CONF_ADVANCED_OPTIONS: True,
            },
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "advanced"
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                CONF_TOP_P: 0.7,
                CONF_TEMPERATURE: 0.2,
                CONF_SHORTEN_TOOL_CALL_ID: False,
            },
        )
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "reconfigure_successful"
        await _settle_entry(hass, entry)
        updated = entry.subentries[ai_task_id].data
        assert updated[CONF_MAX_TOKENS] == 1000
        assert updated[CONF_WEB_SEARCH] is True
        assert updated[CONF_TOP_P] == 0.7
        assert updated[CONF_TEMPERATURE] == 0.2
    finally:
        await _unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_options_flow_management_and_agent_test_round_trip(
    hass: HomeAssistant,
) -> None:
    """Drive the native options menu exactly as the HA frontend does."""
    entry = _make_entry()
    await _setup_entry(hass, entry)
    try:
        conversation_id = _subentry_id(entry, "conversation")
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.MENU
        assert result["step_id"] == "init"
        assert set(result["menu_options"]) == {
            "test_agent",
            "manage_memory",
            "repeat_protection", "review_repeat", "custom_headers", "manage_knowledge",
        }

        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "manage_memory"}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "manage_memory"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"panel_path": "/extended-openai/data-memory/memories"}
        )
        assert result["type"] is FlowResultType.MENU

        with patch(
            f"{CONFIG_FLOW_MODULE}.async_test_agent",
            AsyncMock(return_value=SimpleNamespace(as_text=lambda: "agent test passed")),
        ) as test_agent:
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"next_step_id": "test_agent"}
            )
            assert result["type"] is FlowResultType.FORM
            assert result["step_id"] == "test_agent"
            result = await hass.config_entries.options.async_configure(
                result["flow_id"], {"agent_id": conversation_id}
            )

        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "test_result"
        report_key = next(key for key in result["data_schema"].schema if key == "report")
        assert report_key.default() == "agent test passed"
        test_agent.assert_awaited_once()

        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"report": "agent test passed"}
        )
        assert result["type"] is FlowResultType.MENU
        assert result["step_id"] == "init"

        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "manage_knowledge"}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "manage_knowledge"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"panel_path": "/extended-openai/data-memory/knowledge"}
        )
        assert result["type"] is FlowResultType.MENU
    finally:
        await _unload_entry(hass, entry)

@pytest.mark.parametrize("advanced", [False, True])
@pytest.mark.parametrize("invalid", ["web_search", "output_limit"])
async def test_ai_task_flow_rejects_incompatible_request_before_persistence(hass, advanced, invalid):
    """Keep invalid Basic fields editable even when Advanced is requested."""
    entry = _make_entry()
    await _setup_entry(hass, entry)
    try:
        existing_ids = set(entry.subentries)
        result = await hass.config_entries.subentries.async_init(
            (entry.entry_id, "ai_task_data"), context={"source": SOURCE_USER}
        )
        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                CONF_NAME: "Invalid Task",
                CONF_CHAT_MODEL: "gpt-4o",
                CONF_API_MODE: "chat_completions",
                CONF_MAX_TOKENS: 20000 if invalid == "output_limit" else 500,
                CONF_WEB_SEARCH: invalid == "web_search",
                CONF_ADVANCED_OPTIONS: advanced,
            },
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "init"
        assert result["errors"] == {"base": "invalid_request"}
        assert result["description_placeholders"]["reason"]
        assert set(entry.subentries) == existing_ids

        result = await hass.config_entries.subentries.async_configure(
            result["flow_id"],
            {
                CONF_NAME: "Corrected Task",
                CONF_CHAT_MODEL: "gpt-4o",
                CONF_API_MODE: "chat_completions",
                CONF_MAX_TOKENS: 500,
                CONF_WEB_SEARCH: False,
                CONF_ADVANCED_OPTIONS: advanced,
            },
        )
        if advanced:
            assert result["step_id"] == "advanced"
            result = await hass.config_entries.subentries.async_configure(
                result["flow_id"], {CONF_SHORTEN_TOOL_CALL_ID: True}
            )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        (saved_id,) = set(entry.subentries) - existing_ids
        assert entry.subentries[saved_id].data[CONF_MAX_TOKENS] == 500
    finally:
        await _unload_entry(hass, entry)

@pytest.mark.parametrize("api_mode", ["chat_completions", "responses"])
async def test_text_only_agent_diagnostic_accepts_provider_without_functions(hass, monkeypatch, api_mode):
    from custom_components.extended_openai_conversation_responses.agent_test import async_test_agent
    entry = _make_entry(conversation_data={
        **agent_config_defaults(),
        "chat_model": "custom-text-only-model",
        "api_mode": api_mode,
        "functions": "[]",
        "max_function_calls_per_conversation": 0,
        "memory_mode": "off",
        "knowledge_enabled": False,
        "archive_enabled": False,
        "guest_mode_enabled": False,
        "function_groups": [],
    })
    await _setup_entry(hass, entry)
    async def text_provider(**kwargs):
        assert "tools" not in kwargs
        assert "tool_choice" not in kwargs
        if api_mode == "chat_completions":
            return SimpleNamespace(choices=[
                SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="OK"))
            ], usage=None)
        return SimpleNamespace(status="completed", output=[
            SimpleNamespace(type="message", role="assistant", content=[
                SimpleNamespace(type="output_text", text="OK")
            ])
        ], usage=None)
    create = AsyncMock(side_effect=text_provider)
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), responses=SimpleNamespace(create=create))
    monkeypatch.setattr(entry, "runtime_data", client)
    subentry = next(item for item in entry.subentries.values() if item.subentry_type == "conversation")
    result = await async_test_agent(hass, entry, subentry)
    checks = {check.name: check for check in result.checks}
    assert result.status != "Failed"
    assert checks["Model access"].status == "Passed"
    assert checks["Function calling"].status == "Skipped"
    create.assert_awaited_once()
    await _unload_entry(hass, entry)


@pytest.mark.parametrize(
    "change",
    [
        "clear_temperature",
        "basic_first",
        "same_field",
        "removed",
        "provider",
        "provider_removed",
        "unloaded",
        "sibling",
        "sequential",
    ],
)
async def test_ai_task_native_forms_protect_overlapping_edits(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """Overlapping form submissions must not resurrect stale provider options."""
    from types import MappingProxyType

    from homeassistant.components import ai_task
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.helpers import entity_registry as er

    from custom_components.extended_openai_conversation_responses.const import (
        API_MODE_CHAT_COMPLETIONS,
    )
    from tests_real_ha.test_ai_task_provider_wire import _text_reply, _wire

    mode = API_MODE_CHAT_COMPLETIONS
    saved = {
        CONF_CHAT_MODEL: "gpt-4.1-mini",
        CONF_API_MODE: mode,
        CONF_MAX_TOKENS: 500,
        CONF_TEMPERATURE: 0.2,
    }
    entry = _make_entry(ai_task_data=saved)
    await _setup_entry(hass, entry)
    flows = hass.config_entries.subentries
    configure = flows.async_configure
    task_id = _subentry_id(entry, "ai_task_data")

    async def open_form():
        form = await entry.start_subentry_reconfigure_flow(hass, task_id)
        assert form["type"] is FlowResultType.FORM
        assert form["step_id"] == "init"
        return form["flow_id"]

    try:
        if change == "sibling":
            other = ConfigSubentry(
                subentry_type="ai_task_data",
                title="Other task",
                unique_id=None,
                data=MappingProxyType(dict(saved)),
            )
            assert hass.config_entries.async_add_subentry(entry, other)
            await _settle_entry(hass, entry)

        stale_fields = {CONF_MAX_TOKENS: 1371, CONF_ADVANCED_OPTIONS: False}
        expected = dict(saved)
        first = await open_form()
        if change in {"clear_temperature", "basic_first", "sequential"}:
            advanced = await configure(first, {CONF_ADVANCED_OPTIONS: True})
            assert advanced["step_id"] == "advanced"
            if change == "basic_first":
                basic = await open_form()
                result = await configure(basic, stale_fields)
                expected[CONF_MAX_TOKENS] = 1371
                expected[CONF_ADVANCED_OPTIONS] = False
                pending = first
                stale_fields = {"clear_temperature": True}
            else:
                if change != "sequential":
                    pending = await open_form()
                result = await configure(first, {"clear_temperature": True})
                del expected[CONF_TEMPERATURE]
                expected[CONF_ADVANCED_OPTIONS] = True
            assert result["reason"] == "reconfigure_successful"
        else:
            pending = first
            if change == "same_field":
                result = await configure(await open_form(), {CONF_MAX_TOKENS: 912})
                assert result["reason"] == "reconfigure_successful"
                expected[CONF_MAX_TOKENS] = 912
            elif change == "removed":
                assert hass.config_entries.async_remove_subentry(entry, task_id)
            elif change == "provider":
                assert hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_ORGANIZATION: "org-replacement"}
                )
            elif change == "provider_removed":
                await hass.config_entries.async_remove(entry.entry_id)
                await hass.async_block_till_done()
                result = await configure(pending, stale_fields)
                assert result["type"] is FlowResultType.ABORT
                assert result["reason"] == "entry_not_loaded"
                assert hass.config_entries.async_get_entry(entry.entry_id) is None
                return
            elif change == "unloaded":
                await _unload_entry(hass, entry)
                rejected = await configure(pending, stale_fields)
                assert rejected["errors"] == {"base": "task_changed"}
                assert dict(entry.subentries[task_id].data) == expected
                flows.async_abort(pending)
                return
            else:
                assert hass.config_entries.async_update_subentry(
                    entry, other, data={**saved, CONF_MAX_TOKENS: 978}
                )
        await _settle_entry(hass, entry)
        if change == "sequential":
            pending = await open_form()
        if change != "removed":
            assert dict(entry.subentries[task_id].data) == expected
        if change in {"sibling", "sequential"}:
            accepted = await configure(pending, stale_fields)
            assert accepted["reason"] == "reconfigure_successful"
            expected.update(stale_fields)
        else:
            for _ in range(2):
                rejected = await configure(pending, stale_fields)
                assert rejected["type"] is FlowResultType.FORM
                assert rejected["errors"] == {"base": "task_changed"}
                assert rejected["step_id"] == (
                    "advanced" if change == "basic_first" else "init"
                )
                suggestions = _suggested_values(rejected["data_schema"])
                for key, value in stale_fields.items():
                    assert suggestions[key] == value
            flows.async_abort(pending)
        await _settle_entry(hass, entry)
        assert await hass.config_entries.async_reload(entry.entry_id)
        await _settle_entry(hass, entry)
        if change == "removed":
            assert task_id not in entry.subentries
            return
        assert dict(entry.subentries[task_id].data) == expected
        if change == "sibling":
            assert entry.subentries[other.subentry_id].data[CONF_MAX_TOKENS] == 978

        # Inspect actual serialized JSON with a mock HTTP transport, including
        # key absence (a JSON null is not equivalent to removing an override).
        entity_id = er.async_get(hass).async_get_entity_id(
            ai_task.DOMAIN, DOMAIN, task_id
        )
        assert entity_id is not None
        wire = _wire(monkeypatch, entry, [_text_reply(mode, "Done")])
        reply = await ai_task.async_generate_data(
            hass, task_name="Review edits", entity_id=entity_id, instructions="Say Done"
        )
        assert reply.data == "Done"
        (request,) = wire.requests
        body = request["body"]
        assert body["model"] == saved[CONF_CHAT_MODEL]
        assert (
            body.get("max_completion_tokens", body.get("max_tokens"))
            == expected[CONF_MAX_TOKENS]
        )
        if CONF_TEMPERATURE in expected:
            assert body[CONF_TEMPERATURE] == expected[CONF_TEMPERATURE]
        else:
            assert CONF_TEMPERATURE not in body
    finally:
        await _unload_entry(hass, entry)


@pytest.mark.asyncio
async def test_repeat_settings_and_single_use_review(hass):
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.extended_openai_conversation_responses import repeat_protection as rp

    entry = _make_entry()
    await _setup_entry(hass, entry)
    options = hass.config_entries.options

    async def open_step(step):
        form = await options.async_init(entry.entry_id)
        return await options.async_configure(form["flow_id"], {"next_step_id":step})

    try:
        assert (await open_step("review_repeat"))["reason"] == "no_repeats"
        form = await open_step("repeat_protection")
        result = await options.async_configure(form["flow_id"], {
            "lock_unlock":True, "cover_open_cover":False, "script_turn_on":False,
        })
        assert result["type"] is FlowResultType.CREATE_ENTRY
        await _settle_entry(hass, entry)
        assert entry.options["lock_unlock"] is True
        child = entry.subentries[_subentry_id(entry, "conversation")]
        entity = SimpleNamespace(entry=entry, subentry=child, hass=hass)
        effect = {"domain":"lock","service":"unlock","data":{"entity_id":["lock.front"]},"user_id":"user-one"}
        rp.check_repeat(entity, effect, "A")
        rp.check_repeat(entity, {**effect,"user_id":"user-two"}, "B")
        with pytest.raises(HomeAssistantError, match="Repeat held"):
            rp.check_repeat(entity, effect, "A")
        form = await open_step("review_repeat")
        token = rp.pending(hass,entry.entry_id)[0].token
        assert "lock.front" in str(form["data_schema"].schema["operation"].config)
        result = await options.async_configure(form["flow_id"], {"operation":token,"approve":True})
        assert result["reason"] == "repeat_approved"
        assert not rp.approve(hass,entry.entry_id,token)
        rp.check_repeat(entity, effect, "A")
        with pytest.raises(HomeAssistantError, match="Repeat held"):
            rp.check_repeat(entity, effect, "A")
        form = await open_step("review_repeat")
        record = rp.pending(hass, entry.entry_id)[0]
        record.expires = 0
        result = await options.async_configure(form["flow_id"], {"operation":record.token,"approve":True})
        assert result["reason"] == "repeat_not_approved"
        rp.check_repeat(entity, effect, "A")
        with pytest.raises(HomeAssistantError, match="additional arguments"):
            rp.check_repeat(entity, {**effect,"data":{**effect["data"],"code":"sensitive"}}, "C")
        assert not rp.pending(hass,entry.entry_id)
    finally:
        await _unload_entry(hass,entry)

@pytest.mark.asyncio
async def test_custom_header_admin_draft_probe_save_remove(hass, monkeypatch):
    from homeassistant.components.http.const import KEY_HASS_USER
    from homeassistant.helpers.http import current_request
    from custom_components.extended_openai_conversation_responses import helpers
    from custom_components.extended_openai_conversation_responses.const import CONF_CUSTOM_HTTP_HEADERS as FIELD

    entry = _make_entry()
    await _setup_entry(hass, entry)
    options = hass.config_entries.options
    secret = "sample-header-secret"
    sent = []
    def respond(request):
        sent.append((request.headers.get("x-gateway"),request.headers.get("authorization")))
        return httpx.Response(200, json={"object": "list", "data": []})

    async def open_step():
        form = await options.async_init(entry.entry_id)
        return await options.async_configure(form["flow_id"], {"next_step_id": "custom_headers"})

    async def submit(action=None, **data):
        result = await options.async_configure(flow_id, {"next_step_id":action} if action else data)
        assert secret not in repr(result)
        return result

    try:
        assert (await open_step())["reason"] == "header_admin"
        user = SimpleNamespace(is_admin=True, is_active=True,id="admin")
        with current_request.set({KEY_HASS_USER:user}):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as shared:
                from custom_components.extended_openai_conversation_responses import custom_headers as ch
                monkeypatch.setattr(ch, "create_async_httpx_client", lambda hass: shared)
                monkeypatch.setattr(helpers, "get_async_client", lambda hass: shared)
                form = await open_step()
                flow_id = form["flow_id"]
                assert "header_save" not in form["menu_options"]
                await submit("header_add")
                for name, value, error in (
                    ("X-Gateway", secret + " ", "header_value"),
                    ("X Invalid Name", secret, "header_name"),
                    ("Host", secret, "header_reserved"),
                ):
                    retry = await submit(name=name, value=value)
                    assert retry["errors"] == {"base": error}
                    schema = retry["data_schema"]
                    assert _suggested_values(schema) == {"name": name}
                    # Suggestions must not become defaults when clearing to cancel.
                    assert schema({}) == {}
                await submit(name="X-Gateway",value=secret)
                await submit("header_add")
                duplicate = await submit(name="x-gateway", value=secret)
                assert duplicate["errors"]["base"] == "header_duplicate"
                assert _suggested_values(duplicate["data_schema"]) == {"name": "x-gateway"}
                assert (await submit(name="authorization",value="override"))["step_id"] == "header_override"
                await submit(approve=False)
                await submit("header_add")
                await submit(name="authorization",value="override")
                await submit(approve=True)
                await submit("header_test")
                tested = await submit(confirm=True)
                assert sent == [(secret,"override")], tested
                assert "header_save" in tested["menu_options"]
                await submit("header_add")
                assert (await submit(name="X-Another"))["errors"]["base"] == "header_value"
                assert (await submit(value="unlabelled"))["errors"]["base"] == "header_name"
                assert "header_save" in (await submit())["menu_options"]
                assert FIELD not in entry.data
                await submit("header_save")
                assert (await submit(confirm=True))["reason"] == "header_saved"
                assert entry.data[FIELD]["headers"]["X-Gateway"] == secret
                await hass.async_block_till_done(wait_background_tasks=True)
                assert entry.state is ConfigEntryState.LOADED
                change = await entry.start_reconfigure_flow(hass)
                refused = await hass.config_entries.flow.async_configure(
                    change["flow_id"],
                    {CONF_API_PROVIDER:"openai",CONF_BASE_URL:"https://another.example/v1"},
                )
                assert refused["errors"] == {"base":"header_destination"}
                masked = await hass.config_entries.flow.async_configure(
                    change["flow_id"],
                    {CONF_API_PROVIDER:"openai",CONF_BASE_URL:DEFAULT_CONF_BASE_URL},
                )
                assert masked["errors"] == {"base":"header_masks_key"}
                hass.config_entries.flow.async_abort(change["flow_id"])
                reauth = await entry.start_reauth_flow(hass)
                assert reauth["reason"] == "header_masks_key"
                from homeassistant.helpers import issue_registry as ir
                from custom_components.extended_openai_conversation_responses import provider_errors

                rejection = Exception("unauthorized")
                rejection.status_code = 401
                assert provider_errors.request_reauthentication(hass, entry, rejection)
                issues = ir.async_get(hass)
                issue_id = f"header_auth_{entry.entry_id}"
                issue = issues.async_get_issue(entry.domain, issue_id)
                assert issue.translation_key == "header_auth"
                assert "Custom HTTP headers" in provider_errors.provider_user_message(rejection)
                if hasattr(issues, "async_is_hidden"):
                    assert issue.config_entry_id == entry.entry_id
                assert secret not in repr(issue.translation_placeholders)
                assert issues.async_get_issue("homeassistant", f"config_entry_reauth_{entry.domain}_{entry.entry_id}") is None
                assert sent == [(secret,"override")]
                assert entry.data[CONF_API_KEY] == "sk-config-flow-test"
                form = await open_step()
                assert secret not in repr(form)
                flow_id = form["flow_id"]
                # A skipped reload cannot prove recovery. Testing the saved
                # headers against the repaired gateway can.
                await hass.config_entries.async_reload(entry.entry_id)
                assert issues.async_get_issue(entry.domain, issue_id) is not None

                async def reject_while_testing(*args, **kwargs):
                    assert provider_errors.request_reauthentication(hass, entry, rejection)

                await submit("header_test")
                with patch(f"{CONFIG_FLOW_MODULE}.validate_input", reject_while_testing):
                    await submit(confirm=True)
                assert issues.async_get_issue(entry.domain, issue_id) is not None

                await submit("header_test")
                await submit(confirm=True)
                assert issues.async_get_issue(entry.domain, issue_id) is None
                assert not provider_errors.provider_authentication_rejected(hass, entry)
                assert provider_errors.request_reauthentication(hass, entry, rejection)
                await submit("header_replace")
                await submit(name="X-Gateway")
                retry = await submit(value=secret + " ")
                assert retry["errors"] == {"base": "header_value"}
                assert retry["description_placeholders"]["name"] == "X-Gateway"
                schema = retry["data_schema"]
                assert list(schema.schema) == ["value"]
                assert _suggested_values(schema) == {} and schema({}) == {}
                assert "header_save" not in (await submit())["menu_options"]
                await submit("header_replace")
                await submit(name="X-Gateway")
                await submit(value="new-value")
                await submit("header_test")
                await submit(confirm=True)
                assert sent[-1] == ("new-value", "override")
                assert issues.async_get_issue(entry.domain, issue_id) is not None
                await submit("header_test")
                with patch(f"{CONFIG_FLOW_MODULE}.validate_input", side_effect=ValueError(secret)):
                    failed = await submit(confirm=True)
                assert failed["errors"] == {"base":"header_probe"}
                await submit(confirm=False)
                await submit("header_save")
                await submit(confirm=False)
                await submit("header_discard")
                await submit(confirm=False)
                await submit("header_discard")
                assert (await submit(confirm=True))["reason"] == "header_discarded"
                assert entry.data[FIELD]["headers"]["X-Gateway"] == secret
                flow_id = (await open_step())["flow_id"]
                for name in ("X-Gateway","authorization"):
                    await submit("header_remove")
                    await submit(name=name)
                await submit("header_save")
                assert (await submit(confirm=True))["reason"] == "header_saved"
                await hass.async_block_till_done(wait_background_tasks=True)
                assert FIELD not in entry.data
                assert issues.async_get_issue(entry.domain, issue_id) is None
                flow_id = (await open_step())["flow_id"]
                assert (await submit("header_discard"))["reason"] == "header_closed"
                flow_id = (await open_step())["flow_id"]
                await submit("header_add")
                await submit(name="X-Routing",value="route")
                await submit("header_save")
                user.is_admin = False
                assert (await submit(confirm=True))["reason"] == "header_changed"
                assert FIELD not in entry.data
    finally:
        await _unload_entry(hass,entry)

@pytest.mark.asyncio
async def test_custom_header_native_admin_http(hass,hass_client,hass_admin_user):
    from homeassistant.setup import async_setup_component
    assert await async_setup_component(hass,"config",{"config":{}})
    entry = _make_entry()
    await _setup_entry(hass,entry)
    try:
        client = await hass_client()
        path = "/api/config/config_entries/options/flow"
        response = await client.post(path,json={"handler":entry.entry_id})
        form = await response.json()
        path += "/" + form["flow_id"]
        menu = await (await client.post(path,json={"next_step_id":"custom_headers"})).json()
        assert "header_add" in menu["menu_options"]
        form = await (await client.post(path,json={"next_step_id":"header_add"})).json()
        assert form["data_schema"][1]["selector"]["text"]["type"]=="password"
        menu = await (await client.post(path,json={"name":"X-App","value":"sample-admin-secret"})).json()
        assert "sample-admin-secret" not in repr(menu)
        assert "header_save" in menu["menu_options"]
        assert "custom_http_headers" not in entry.data
        await client.delete(path)
    finally:
        await _unload_entry(hass,entry)

@pytest.mark.asyncio
async def test_custom_header_address_recovery(hass, monkeypatch, hass_admin_user):
    """Only explicit removal with a fresh key may recover an orphaned binding."""
    from homeassistant.components.http.const import KEY_HASS_USER
    from homeassistant.core import Context
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.http import current_request
    from custom_components.extended_openai_conversation_responses.const import CONF_CUSTOM_HTTP_HEADERS as FIELD

    monkeypatch.setenv("OPENAI_BASE_URL", "https://previous.example/v1")
    entry = _make_entry(data={
        CONF_API_KEY: "saved",
        CONF_SKIP_AUTHENTICATION: True,
        FIELD: {"origin":"https://previous.example", "headers":{"Authorization":"override"}, "override":True},
    })
    await _setup_entry(hass, entry)
    try:
        with pytest.raises(HomeAssistantError, match="Custom HTTP headers"):
            await hass.services.async_call(
                DOMAIN, "change_config", {"config_entry":entry.entry_id, CONF_API_KEY:"unused"},
                blocking=True, context=Context(user_id=hass_admin_user.id),
            )
        assert entry.data[CONF_API_KEY] == "saved"
        monkeypatch.setenv("OPENAI_BASE_URL", "https://current.example/v1")
        with current_request.set({KEY_HASS_USER:hass_admin_user}):
            options = hass.config_entries.options
            flow = await options.async_init(entry.entry_id)
            result = await options.async_configure(flow["flow_id"], {"next_step_id":"custom_headers"})
            assert result["reason"] == "header_address"
        form = await entry.start_reconfigure_flow(hass)
        refused = await hass.config_entries.flow.async_configure(form["flow_id"], {
            CONF_API_PROVIDER:"openai", CONF_BASE_URL:"https://current.example/v1",
        })
        assert refused["errors"] == {"base":"header_destination"}
        review = await hass.config_entries.flow.async_configure(form["flow_id"], {
            CONF_API_PROVIDER:"openai", CONF_BASE_URL:"https://current.example/v1",
            "clear_custom_headers":True,
        })
        assert review["step_id"] == "reconfigure_confirm"
        assert FIELD in entry.data
        from custom_components.extended_openai_conversation_responses import helpers
        sent = []

        def respond(request):
            sent.append((request.url.host, request.headers["authorization"]))
            return httpx.Response(200, json={"object":"list", "data":[]})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            monkeypatch.setattr(helpers, "get_async_client", lambda hass: client)
            done = await hass.config_entries.flow.async_configure(
                review["flow_id"], {CONF_API_KEY:"replacement","confirm":True},
            )
            assert done["reason"] == "provider_updated"
            await hass.async_block_till_done(wait_background_tasks=True)
            assert entry.state is ConfigEntryState.LOADED
            assert sent and set(sent) == {("current.example", "Bearer replacement")}
            assert not {"clear_custom_headers",FIELD}.intersection(entry.data)
    finally:
        await _unload_entry(hass,entry)
