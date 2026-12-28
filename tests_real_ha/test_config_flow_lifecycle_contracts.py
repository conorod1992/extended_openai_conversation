"""Config-flow persistence and runtime-consumption contracts through real HA flows."""

from __future__ import annotations

from contextlib import suppress
from copy import deepcopy
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import CONF_API_KEY, CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.extended_openai_conversation_responses.agent_config import (
    agent_config_defaults,
)
from custom_components.extended_openai_conversation_responses.const import (
    CONF_API_PROVIDER,
    CONF_API_VERSION,
    CONF_BASE_URL,
    CONF_ORGANIZATION,
    CONF_SKIP_AUTHENTICATION,
    CONFIG_ENTRY_VERSION,
    DEFAULT_AI_TASK_OPTIONS,
    DEFAULT_API_PROVIDER,
    DEFAULT_CONF_BASE_URL,
    DOMAIN,
)

CONFIG_FLOW_MODULE = (
    "custom_components.extended_openai_conversation_responses.config_flow"
)
INTEGRATION_MODULE = "custom_components.extended_openai_conversation_responses"


def _subentry(subentry_type: str, title: str, data: dict) -> dict:
    return {
        "data": data,
        "subentry_type": subentry_type,
        "title": title,
        "unique_id": None,
    }


def _entry(*, data: dict, options: dict | None = None) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="Lifecycle Contract",
        data=data,
        options=options or {},
        version=CONFIG_ENTRY_VERSION,
        subentries_data=[
            _subentry("conversation", "Conversation", agent_config_defaults()),
            _subentry("ai_task_data", "AI Task", dict(DEFAULT_AI_TASK_OPTIONS)),
        ],
    )


async def _start_user_flow(hass: HomeAssistant) -> dict:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert not result["errors"]
    return result


@pytest.mark.asyncio
async def test_user_flow_persists_exact_provider_data_and_default_subentries(
    hass: HomeAssistant,
) -> None:
    """Explicit falsy/empty provider values survive the public user flow unchanged."""
    submitted = {
        CONF_NAME: "Lifecycle Provider",
        CONF_API_KEY: "sk-lifecycle",
        CONF_BASE_URL: "https://example.test/v1",
        CONF_API_VERSION: "2026-09-01",
        CONF_ORGANIZATION: "",
        CONF_SKIP_AUTHENTICATION: False,
        CONF_API_PROVIDER: "openai",
    }

    with patch(
        f"{CONFIG_FLOW_MODULE}.get_authenticated_client", new_callable=AsyncMock
    ) as authenticate:
        result = await _start_user_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], dict(submitted)
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Lifecycle Provider"
    assert dict(result["data"]) == submitted

    entry = result["result"]
    assert dict(entry.data) == submitted
    assert entry.options == {}
    by_type = {item.subentry_type: item for item in entry.subentries.values()}
    assert dict(by_type["conversation"].data) == agent_config_defaults(new_assistant=True)
    assert dict(by_type["ai_task_data"].data) == dict(DEFAULT_AI_TASK_OPTIONS)

    authenticate.assert_awaited_once()
    assert authenticate.await_args.kwargs["organization"] == ""
    assert authenticate.await_args.kwargs["skip_authentication"] is False


@pytest.mark.asyncio
async def test_user_flow_canonical_url_and_omitted_values_use_defaults(
    hass: HomeAssistant,
) -> None:
    """Omitted optionals use current form defaults instead of falsey fallbacks."""
    with patch(
        f"{CONFIG_FLOW_MODULE}.get_authenticated_client", new_callable=AsyncMock
    ) as authenticate:
        result = await _start_user_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_API_KEY: "sk-defaults", CONF_BASE_URL: DEFAULT_CONF_BASE_URL},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "ChatGPT"
    assert result["data"][CONF_NAME] == "ChatGPT"
    assert result["data"][CONF_API_PROVIDER] == DEFAULT_API_PROVIDER
    assert result["data"][CONF_SKIP_AUTHENTICATION] is False
    assert result["data"][CONF_BASE_URL] == DEFAULT_CONF_BASE_URL
    assert result["result"].version == CONFIG_ENTRY_VERSION
    assert {
        subentry.data["chat_model"] for subentry in result["result"].subentries.values()
    } == {"gpt-6.1-terra"}

    authenticate.assert_awaited_once()
    assert authenticate.await_args.kwargs["base_url"] == DEFAULT_CONF_BASE_URL
    assert authenticate.await_args.kwargs["skip_authentication"] is False


@pytest.mark.asyncio
async def test_user_flow_validation_error_does_not_create_entry(
    hass: HomeAssistant,
) -> None:
    """A failed provider validation leaves config-entry storage untouched."""
    before = tuple(entry.entry_id for entry in hass.config_entries.async_entries(DOMAIN))

    with patch(
        f"{CONFIG_FLOW_MODULE}.validate_input",
        AsyncMock(side_effect=RuntimeError("validation failed")),
    ):
        result = await _start_user_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                CONF_NAME: "Must Not Persist",
                CONF_API_KEY: "sk-invalid",
                CONF_SKIP_AUTHENTICATION: True,
                CONF_API_PROVIDER: "openai",
            },
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "unknown"}
    after = tuple(entry.entry_id for entry in hass.config_entries.async_entries(DOMAIN))
    assert after == before


@pytest.mark.asyncio
async def test_reauth_validation_failure_is_fully_atomic(
    hass: HomeAssistant,
) -> None:
    """Failed reauthentication cannot partially mutate entry or subentry state."""
    entry = _entry(
        data={
            CONF_API_KEY: "expired",
            CONF_API_PROVIDER: "azure",
            CONF_BASE_URL: "https://example.openai.azure.com",
            CONF_API_VERSION: "2026-09-01",
            CONF_ORGANIZATION: "org-before",
            CONF_SKIP_AUTHENTICATION: False,
        },
        options={"preserved_option": "value"},
    )
    entry.add_to_hass(hass)
    before_data = dict(entry.data)
    before_options = dict(entry.options)
    before_subentries = {
        subentry_id: deepcopy(dict(subentry.data))
        for subentry_id, subentry in entry.subentries.items()
    }

    with patch(
        f"{CONFIG_FLOW_MODULE}.validate_input",
        AsyncMock(side_effect=RuntimeError("reauth validation failed")),
    ):
        result = await entry.start_reauth_flow(hass)
        assert result["type"] is FlowResultType.FORM
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_API_KEY: "replacement"}
        )

    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"
    assert result["errors"] == {"base": "unknown"}
    assert dict(entry.data) == before_data
    assert dict(entry.options) == before_options
    assert {
        subentry_id: dict(subentry.data)
        for subentry_id, subentry in entry.subentries.items()
    } == before_subentries


@pytest.mark.asyncio
async def test_user_flow_output_is_consumed_by_runtime_setup(
    hass: HomeAssistant,
) -> None:
    """Automatic setup consumes the exact provider values emitted by the user flow."""
    submitted = {
        CONF_NAME: "Runtime Contract",
        CONF_API_KEY: "sk-runtime-contract",
        CONF_BASE_URL: "https://runtime.example.test/v1",
        CONF_API_VERSION: "2026-09-01",
        CONF_ORGANIZATION: "runtime-org",
        CONF_SKIP_AUTHENTICATION: True,
        CONF_API_PROVIDER: "openai",
    }

    runtime_client = object()
    validate_authenticate = AsyncMock(return_value=object())
    runtime_authenticate = AsyncMock(return_value=runtime_client)
    forward = AsyncMock(return_value=None)
    setup_templates = AsyncMock(return_value=None)
    unload_platforms = AsyncMock(return_value=True)
    unload_templates = AsyncMock(return_value=None)

    result = await _start_user_flow(hass)
    with (
        patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", validate_authenticate),
        patch(f"{INTEGRATION_MODULE}.get_authenticated_client", runtime_authenticate),
        patch(f"{INTEGRATION_MODULE}.DebugOpenAIClientProxy", side_effect=lambda value, **_kwargs: value),
        patch(
            f"{INTEGRATION_MODULE}.PerformanceOpenAIClientProxy",
            side_effect=lambda value, **_kwargs: value,
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", forward),
        patch(f"{INTEGRATION_MODULE}.async_setup_templates", setup_templates),
        patch.object(hass.config_entries, "async_unload_platforms", unload_platforms),
        patch(f"{INTEGRATION_MODULE}.async_unload_templates", unload_templates),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], dict(submitted)
        )
        await hass.async_block_till_done()

        assert result["type"] is FlowResultType.CREATE_ENTRY
        entry = result["result"]
        assert dict(entry.data) == submitted
        assert entry.state is ConfigEntryState.LOADED

        validate_authenticate.assert_awaited_once()
        runtime_authenticate.assert_awaited_once_with(
            hass=hass,
            api_key=submitted[CONF_API_KEY],
            base_url=submitted[CONF_BASE_URL],
            api_version=submitted[CONF_API_VERSION],
            organization=submitted[CONF_ORGANIZATION],
            skip_authentication=submitted[CONF_SKIP_AUTHENTICATION],
            api_provider=submitted[CONF_API_PROVIDER],
            allow_transient_probe_failure=True,
        )
        assert entry.runtime_data is runtime_client

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.NOT_LOADED


def _shared_connection(hass):
    entry = _entry(
        data={
            CONF_API_KEY: "old-private-key",
            CONF_API_PROVIDER: "azure",
            CONF_BASE_URL: "https://old.example/private-path?route=old-secret",
            CONF_API_VERSION: "2025-01-01",
            CONF_ORGANIZATION: "private-org",
            CONF_NAME: "Original name",
            "future_setting": "keep",
        },
        options={"custom": True},
    )
    entry.add_to_hass(hass)
    return entry


async def _review(hass, entry, **fields):
    flow = await entry.start_reconfigure_flow(hass)
    assert flow["step_id"] == "reconfigure"
    assert flow["last_step"] is False
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"],
        {CONF_API_PROVIDER: "openai", CONF_BASE_URL: DEFAULT_CONF_BASE_URL, **fields},
    )
    assert result["step_id"] == "reconfigure_confirm", result.get("errors")
    assert result["last_step"] is True
    for form in (flow, result):
        for secret in (
            "old-private-key",
            "private-path",
            "old-secret",
            "private-org",
            "new-secret",
        ):
            assert secret not in repr(form)
    return result


async def _confirm(hass, form, **fields):
    return await hass.config_entries.flow.async_configure(
        form["flow_id"], {CONF_API_KEY: "replacement-key", **fields}
    )


@pytest.mark.asyncio
async def test_reconfigure_reviews_before_probing_and_preserves_identity(hass):
    """No saved credentials, paths, or URL parameters belong in the review."""
    entry = _shared_connection(hass)
    children = dict(entry.subentries)
    data = dict(entry.data)
    url = "https://gateway.example:8443/v1?route=new-secret"
    with (
        patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", AsyncMock()) as probe,
        patch.object(hass.config_entries, "async_schedule_reload") as schedule,
    ):
        review = await _review(hass, entry, base_url=url)
        assert review["description_placeholders"] == {
            "origin": "https://gateway.example:8443",
            "count": "2",
        }
        missing = await _confirm(hass, review, confirm=False)
        assert missing["errors"] == {"confirm": "confirmation_required"}
        blank = await _confirm(hass, missing, api_key=" ", confirm=True)
        assert blank["errors"] == {"api_key": "invalid_auth"}
        probe.assert_not_awaited()
        assert dict(entry.data) == data
        result = await _confirm(hass, blank, confirm=True)
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "provider_updated"
        schedule.assert_called_once_with(entry.entry_id)
    probe.assert_awaited_once_with(
        hass=hass,
        api_provider="openai",
        api_key="replacement-key",
        base_url=url,
        organization=None,
        api_version=None,
        skip_authentication=False,
        connection_headers_only=True,
    )
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert dict(entry.data) == {
        CONF_NAME: "Original name",
        "future_setting": "keep",
        CONF_API_PROVIDER: "openai",
        CONF_BASE_URL: url,
        CONF_API_KEY: "replacement-key",
        CONF_SKIP_AUTHENTICATION: False,
        "connection_headers_only": True,
    }
    assert entry.options == {"custom": True}
    assert entry.subentries == children
    assert all(entry.subentries[key] is child for key, child in children.items())


@pytest.mark.asyncio
async def test_reconfigure_endpoint_correction_and_cancellation(hass):
    entry = _shared_connection(hass)
    original = dict(entry.data)
    with patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", AsyncMock()) as probe:
        flow = await entry.start_reconfigure_flow(hass)
        for provider, url in (
            ("openai", ""),
            ("openai", "relative"),
            ("azure", DEFAULT_CONF_BASE_URL),
            ("openai", "https://user:pass@example.org/v1"),
            ("openai", "https://example.org/v1#fragment"),
            ("openai", "https://sample.openai.azure.com/openai/v1/"),
            ("openai", "https://example.org](https://other.invalid)"),
        ):
            flow = await hass.config_entries.flow.async_configure(
                flow["flow_id"], {CONF_API_PROVIDER: provider, CONF_BASE_URL: url}
            )
            assert flow["errors"] == {"base": "invalid_reconfigure_endpoint"}
            assert "pass@" not in repr(flow)
        review = await hass.config_entries.flow.async_configure(
            flow["flow_id"],
            {CONF_BASE_URL: DEFAULT_CONF_BASE_URL, CONF_API_PROVIDER: "openai"},
        )
        hass.config_entries.flow.async_abort(review["flow_id"])
        probe.assert_not_awaited()
    assert entry.data == original


@pytest.mark.asyncio
async def test_reconfigure_explicit_apim_and_skip_requires_separate_consent(hass):
    entry = _shared_connection(hass)
    with (
        patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", AsyncMock()) as probe,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        review = await _review(
            hass,
            entry,
            base_url="https://sample.azure-api.net/custom/v1",
            skip_authentication=True,
            organization="new-org",
        )
        missing = await _confirm(hass, review)
        assert missing["errors"] == {"confirm_without_probe": "confirmation_required"}
        probe.assert_not_awaited()
        result = await _confirm(hass, missing, confirm_without_probe=True)
        assert result["reason"] == "provider_updated"
        assert entry.data["explicit_openai_apim"] is True
        assert entry.data[CONF_ORGANIZATION] == "new-org"
        assert entry.data[CONF_SKIP_AUTHENTICATION] is True
        assert probe.await_args.kwargs["skip_authentication"] is True


@pytest.mark.asyncio
async def test_reconfigure_credential_failures_are_retryable_and_private(hass):
    from openai import OpenAIError

    entry = _shared_connection(hass)
    original = dict(entry.data)
    with patch(
        f"{CONFIG_FLOW_MODULE}.get_authenticated_client",
        AsyncMock(
            side_effect=[OpenAIError("private-one"), RuntimeError("private-two")]
        ),
    ):
        review = await _review(hass, entry)
        for category in ("provider_error", "unknown"):
            review = await _confirm(hass, review, confirm=True)
            assert review["errors"] == {"base": category}
            assert "private" not in repr(review)
            assert "replacement-key" not in repr(review)
            assert entry.data == original


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "probe", "rules", "restore"])
async def test_reconfigure_rechecks_ownership_after_async_boundaries(hass, when):
    from custom_components.extended_openai_conversation_responses import (
        provider_credentials as credentials,
    )

    entry = _shared_connection(hass)
    winner = {**entry.data, CONF_API_KEY: "concurrent-key"}

    def change():
        hass.config_entries.async_update_entry(entry, data=winner)

    async def probe(**kwargs):
        if when == "probe":
            change()

    async def validate(*args, **kwargs):
        if when == "rules":
            change()
        if when == "restore":
            hass.data[credentials.PROVIDER_RESTORE_OWNERS] = {entry.entry_id: "agent"}

    with (
        patch(
            f"{CONFIG_FLOW_MODULE}.get_authenticated_client",
            AsyncMock(side_effect=probe),
        ) as authenticate,
        patch.object(credentials, "async_validate_agent_provider_request", validate),
        patch.object(hass.config_entries, "async_schedule_reload") as reload,
    ):
        review = await _review(hass, entry)
        if when == "before":
            change()
        result = await _confirm(hass, review, confirm=True)
        if when == "before":
            authenticate.assert_not_awaited()
        assert result["reason"] == "provider_changed"
        assert entry.data[CONF_API_KEY] == (
            "old-private-key" if when == "restore" else "concurrent-key"
        )
        reload.assert_not_called()


@pytest.mark.asyncio
async def test_reauth_does_not_send_a_key_to_another_destination(hass):
    entry = _shared_connection(hass)
    flow = await entry.start_reauth_flow(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_BASE_URL: "https://other.example"}
    )
    with patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", AsyncMock()) as probe:
        result = await _confirm(hass, flow)
        assert result["reason"] == "provider_changed"
        probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_reauth_refuses_blank_key_even_when_model_probe_is_skipped(hass):
    entry = _entry(data={CONF_API_KEY: "existing", CONF_SKIP_AUTHENTICATION: True})
    entry.add_to_hass(hass)
    flow = await entry.start_reauth_flow(hass)
    with (
        patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", AsyncMock()) as probe,
        patch.object(hass.config_entries, "async_schedule_reload") as schedule,
    ):
        result = await _confirm(hass, flow, api_key="   ")
        assert entry.data[CONF_API_KEY] == "existing"
        assert result["errors"] == {CONF_API_KEY: "invalid_auth"}
        probe.assert_not_awaited()
        schedule.assert_not_called()
        result = await _confirm(hass, result)
        assert result["reason"] == "reauth_successful"
        assert entry.data[CONF_API_KEY] == "replacement-key"
        schedule.assert_called_once_with(entry.entry_id)


@pytest.mark.asyncio
async def test_reauth_invalid_legacy_endpoint_keeps_credential(hass, monkeypatch):
    monkeypatch.delenv("OPENAI_API_VERSION", raising=False)
    entry = _entry(data={CONF_API_KEY: "old", CONF_API_PROVIDER: "azure"})
    entry.add_to_hass(hass)
    flow = await entry.start_reauth_flow(hass)
    result = await _confirm(hass, flow)
    assert result["errors"] == {"base": "invalid_provider_endpoint"}
    assert entry.data[CONF_API_KEY] == "old"


@pytest.mark.asyncio
async def test_live_provider_change_uses_new_key_and_reloads_once(hass):
    """Use Core's actual update listener and the SDK with a synthetic HTTP transport."""
    import httpx

    entry = _entry(data={CONF_API_KEY: "first", CONF_BASE_URL: DEFAULT_CONF_BASE_URL})
    entry.add_to_hass(hass)
    children = dict(entry.subentries)
    probes = []

    async def transport(request):
        probes.append(
            (request.method, str(request.url), request.headers.get("authorization"))
        )
        return httpx.Response(200, json={"object": "list", "data": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with patch(
            f"{INTEGRATION_MODULE}.helpers.get_async_client", return_value=client
        ):
            assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()
            old_client = entry.runtime_data
            review = await _review(
                hass, entry, base_url="https://gateway.test/v1?tenant=example"
            )
            assert probes == [
                ("GET", "https://api.openai.com/v1/models", "Bearer first")
            ]
            result = await _confirm(hass, review, confirm=True)
            assert result["reason"] == "provider_updated"
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.LOADED
            assert entry.runtime_data is not old_client
            assert (
                probes[1:]
                == [
                    (
                        "GET",
                        "https://gateway.test/v1/models?tenant=example",
                        "Bearer replacement-key",
                    ),
                ]
                * 2
            )  # Validation and exactly one new runtime client.
            assert entry.subentries == children
            assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["conversation", "ai_task_data"])
async def test_reconfigure_refuses_unsupported_existing_assistant(hass, kind):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data={CONF_API_KEY: "old", CONF_API_PROVIDER: "openai"},
        subentries_data=[
            _subentry(
                kind,
                "Uses search",
                {
                    "chat_model": "gpt-5.6",
                    "api_mode": "responses",
                    "web_search": True,
                },
            )
        ],
    )
    entry.add_to_hass(hass)
    review = await _review(hass, entry, base_url="https://gateway.example/v1")
    with patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", AsyncMock()):
        result = await _confirm(hass, review, confirm=True)
    assert result["reason"] == "provider_incompatible"
    assert result["description_placeholders"] == {"agent": "Uses search"}
    assert entry.data == {CONF_API_KEY: "old", CONF_API_PROVIDER: "openai"}


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["reconfigure", "reauth", "management"])
async def test_provider_change_does_not_claim_rollback_on_reload_error(hass, source):
    from custom_components.extended_openai_conversation_responses import (
        provider_credentials as credentials,
    )

    entry = _shared_connection(hass)
    with (
        patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", AsyncMock()),
        patch.object(credentials, "get_authenticated_client", AsyncMock()),
        patch.object(
            hass.config_entries,
            "async_schedule_reload",
            side_effect=RuntimeError("private"),
        ),
    ):
        if source == "management":
            with pytest.raises(
                credentials.ProviderCommitError, match="before retrying"
            ) as err:
                await credentials.async_replace_api_key(hass, entry, "replacement-key")
            assert "private" not in str(err.value)
        else:
            if source == "reauth":
                result = await _confirm(hass, await entry.start_reauth_flow(hass))
            else:
                result = await _confirm(hass, await _review(hass, entry), confirm=True)
            assert result["reason"] == "provider_update_uncertain"
            assert "private" not in repr(result)
    assert entry.data[CONF_API_KEY] == "replacement-key"


@pytest.mark.asyncio
async def test_reconfigure_blocks_pending_provider_recovery(hass):
    from custom_components.extended_openai_conversation_responses.provider_credentials import (
        PROVIDER_RESTORE_UNREADABLE,
    )

    entry = _shared_connection(hass)
    hass.data[PROVIDER_RESTORE_UNREADABLE] = {entry.entry_id: True}
    result = await entry.start_reconfigure_flow(hass)
    assert result["reason"] == "provider_changed"


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["reconfigure", "reauth"])
async def test_other_integration_entry_cannot_be_updated(hass, source):
    other = MockConfigEntry(domain="other", data={CONF_API_KEY: "other"})
    other.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"entry_id": other.entry_id, "source": source}
    )
    assert result["reason"] == "reauth_failed"


@pytest.mark.asyncio
async def test_old_management_page_cannot_forward_a_key_after_native_reconfigure(
    hass, hass_ws_client
):
    """Use the catalogue and credential command over a real admin WebSocket."""
    from custom_components.extended_openai_conversation_responses import (
        provider_credentials,
    )
    from custom_components.extended_openai_conversation_responses.management_loading_performance import (
        async_agent_catalog,
    )
    from tests_real_ha.test_management_backend_acceptance import (
        WS_COMMAND,
        _admin_client,
    )

    entry = _entry(
        data={
            CONF_API_KEY: "synthetic-old",
            CONF_BASE_URL: DEFAULT_CONF_BASE_URL,
            CONF_SKIP_AUTHENTICATION: True,
        }
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = await _admin_client(hass, hass_ws_client)

    async def revision():
        await client.send_json_auto_id({"type": WS_COMMAND, "action": "agents"})
        response = await client.receive_json()
        assert response["success"]
        assert "synthetic-old" not in repr(response)
        row = response["result"]["agents"][0]
        assert row["provider_validation_skipped"] is True
        return row["provider_revision"]

    previous = await revision()
    public = await async_agent_catalog(hass, "viewer", is_admin=False)
    assert public["agents"]
    for row in public["agents"]:
        assert "provider_revision" not in row
        assert "provider_validation_skipped" not in row
    review = await _review(
        hass, entry, base_url="https://other.example/v1", skip_authentication=True
    )
    result = await _confirm(hass, review, confirm_without_probe=True)
    assert result["reason"] == "provider_updated"
    await hass.async_block_till_done()
    current = await revision()
    assert previous != current
    with patch.object(
        provider_credentials, "get_authenticated_client", AsyncMock()
    ) as validate:
        for expected in (previous, current):
            await client.send_json_auto_id(
                {
                    "type": provider_credentials.WS_UPDATE_API_KEY,
                    "entry_id": entry.entry_id,
                    "provider_revision": expected,
                    "api_key": "rotated-key",
                }
            )
            response = await client.receive_json()
            assert "rotated-key" not in repr(response)
            if expected == previous:
                assert not response["success"]
                assert "Refresh the page" in response["error"]["message"]
                validate.assert_not_awaited()
                assert entry.data[CONF_API_KEY] == "replacement-key"
            else:
                assert response["success"]
                validate.assert_awaited_once()
                assert entry.data[CONF_API_KEY] == "rotated-key"
                await hass.async_block_till_done()
                assert response["result"]["provider_revision"] == await revision()
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["reconfigure", "reauth"])
async def test_cancel_during_provider_probe_cannot_apply_settings(hass, kind):
    """Closing the flow must retire the in-flight validation result."""
    from homeassistant.data_entry_flow import UnknownFlow

    entry = _shared_connection(hass)
    review = (
        await _review(hass, entry)
        if kind == "reconfigure"
        else await entry.start_reauth_flow(hass)
    )
    original = dict(entry.data)

    async def cancel(**kwargs):
        hass.config_entries.flow.async_abort(review["flow_id"])

    with (
        patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", cancel),
        patch.object(hass.config_entries, "async_schedule_reload") as schedule,
    ):
        # Some Core versions discard the response for an already closed flow.
        with suppress(UnknownFlow):
            result = await _confirm(
                hass, review, **({"confirm": True} if kind == "reconfigure" else {})
            )
            assert result["reason"] == "provider_changed"
        assert entry.data == original
        schedule.assert_not_called()


@pytest.mark.asyncio
async def test_reconfigure_cannot_publish_while_old_connection_is_loading(hass):
    """An in-progress setup would otherwise install a client for the old endpoint."""
    import asyncio

    entry = _shared_connection(hass)
    review = await _review(hass, entry)
    original = dict(entry.data)
    started, release = asyncio.Event(), asyncio.Event()

    async def loading(**kwargs):
        started.set()
        await release.wait()
        return AsyncMock()

    with (
        patch(f"{INTEGRATION_MODULE}.get_authenticated_client", loading),
        patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", AsyncMock()) as probe,
    ):
        setup = hass.async_create_task(hass.config_entries.async_setup(entry.entry_id))
        try:
            await asyncio.wait_for(started.wait(), 10)
            assert entry.state is ConfigEntryState.SETUP_IN_PROGRESS
            result = await _confirm(hass, review, confirm=True)
            assert result["reason"] == "provider_changed"
            probe.assert_not_awaited()
            assert entry.data == original
        finally:
            release.set()
            await setup
            await hass.async_block_till_done()


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", ["child", "rules", "unreadable"])
async def test_reconfigure_requires_current_dependants_at_commit(hass, concurrent):
    """A first write with unreadable recovery can leave the original empty digest."""
    from custom_components.extended_openai_conversation_responses import (
        provider_credentials as credentials,
    )
    from custom_components.extended_openai_conversation_responses.request_rules import (
        async_get_request_rules,
    )

    entry = _shared_connection(hass)
    original = dict(entry.data)
    child = next(
        s for s in entry.subentries.values() if s.subentry_type == "conversation"
    )
    rules = await async_get_request_rules(hass, entry.entry_id, child.subentry_id)
    revision = rules.revision()
    review = await _review(hass, entry)

    async def concurrent_edit(_hass, subentry_type, *args, **kwargs):
        if subentry_type != "ai_task_data":
            return
        if concurrent == "child":
            hass.config_entries.async_update_subentry(
                entry, child, data={**child.data, "chat_model": "different"}
            )
        elif concurrent == "rules":
            await rules.async_set_defaults(rules.snapshot()["defaults"])
            assert rules.revision() != revision
        else:
            save = rules._store.async_save

            async def lost_ack(data):
                await save(data)
                raise OSError("lost acknowledgement")

            with (
                patch.object(rules._store, "async_save", lost_ack),
                patch.object(
                    rules._store, "async_load", AsyncMock(side_effect=OSError)
                ),
                pytest.raises(OSError, match="lost acknowledgement"),
            ):
                await rules.async_set_defaults(rules.snapshot()["defaults"])
            assert not rules.routing_available
            assert rules.revision() == revision

    with (
        patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", AsyncMock()),
        patch.object(
            credentials, "async_validate_agent_provider_request", concurrent_edit
        ),
        patch.object(hass.config_entries, "async_schedule_reload") as schedule,
    ):
        result = await _confirm(hass, review, confirm=True)
        assert result["reason"] == "provider_changed"
        assert entry.data == original
        schedule.assert_not_called()


@pytest.mark.asyncio
async def test_opt_in_isolation_probes_and_saves_only_after_consent(hass):
    entry = _shared_connection(hass)
    with (
        patch(f"{CONFIG_FLOW_MODULE}.get_authenticated_client", AsyncMock()) as probe,
        patch.object(hass.config_entries, "async_schedule_reload"),
    ):
        review = await _review(hass, entry, base_url="https://old.example/v1")
        probe.assert_not_awaited()
        retained = await _confirm(hass, review, confirm=True)
        assert retained["reason"] == "provider_updated"
        assert "connection_headers_only" not in probe.await_args.kwargs
        assert "connection_headers_only" not in entry.data

        probe.reset_mock()
        review = await _review(hass, entry, base_url="https://old.example/v1")
        probe.assert_not_awaited()
        result = await _confirm(hass, review, confirm=True, connection_headers_only=True)
        assert result["reason"] == "provider_updated"
        assert probe.await_args.kwargs["connection_headers_only"] is True
        assert entry.data["connection_headers_only"] is True
