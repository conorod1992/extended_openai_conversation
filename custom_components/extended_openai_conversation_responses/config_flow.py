"""Config flow for Extended OpenAI Conversation (Responses)."""

from __future__ import annotations

from collections.abc import Collection, Mapping
import logging
import os
import re
import types
from typing import Any
from urllib.parse import urlsplit

from openai import AsyncOpenAI, OpenAIError
import voluptuous as vol
import yaml

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
    UnknownEntry,
)
from homeassistant.const import CONF_API_KEY, CONF_NAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .agent_config import (
    AgentConfigError,
    agent_config_defaults,
    normalize_agent_config,
    project_agent_config_fields,
    validate_agent_title,
)
from .agent_test import async_test_agent
from .const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_OPTIONS,
    API_PROVIDERS,
    CONF_ADVANCED_OPTIONS,
    CONF_API_MODE,
    CONF_API_PROVIDER,
    CONF_API_VERSION,
    CONF_BASE_URL,
    CONF_CHAT_MODEL,
    CONF_COMPATIBLE_REPLIES,
    CONF_CONNECTION_HEADERS_ONLY,
    CONF_CUSTOM_HTTP_HEADERS,
    CONF_MAX_TOKENS,
    CONF_ORGANIZATION,
    CONF_PROVIDER_TIMEOUT,
    CONF_REASONING_EFFORT,
    CONF_SERVICE_TIER,
    CONF_SETUP_CHECK,
    CONF_SETUP_MODEL,
    CONF_SHORTEN_TOOL_CALL_ID,
    CONF_SKILLS,
    CONF_SKIP_AUTHENTICATION,
    CONF_TEMPERATURE,
    CONF_TOP_P,
    CONF_WEB_SEARCH,
    CONFIG_ENTRY_VERSION,
    DEFAULT_ADVANCED_OPTIONS,
    DEFAULT_AI_TASK_NAME,
    DEFAULT_AI_TASK_OPTIONS,
    DEFAULT_AI_TASK_PROVIDER_TIMEOUT,
    DEFAULT_API_MODE,
    DEFAULT_API_PROVIDER,
    DEFAULT_CHAT_MODEL,
    DEFAULT_CONF_BASE_URL,
    DEFAULT_CONF_FUNCTION_TOOLS,
    DEFAULT_CONVERSATION_NAME,
    DEFAULT_MAX_TOKENS,
    DEFAULT_NAME,
    DEFAULT_SERVICE_TIER,
    DEFAULT_SHORTEN_TOOL_CALL_ID,
    DEFAULT_SKIP_AUTHENTICATION,
    DEFAULT_TEMPERATURE,
    DEFAULT_TOP_P,
    DEFAULT_WEB_SEARCH,
    DOMAIN,
    MAX_PROVIDER_TIMEOUT,
    MIN_PROVIDER_TIMEOUT,
)
from .custom_headers import bound_to_destination, masks_api_key
from .ha_schema import schema_for_ha
from .header_flow import HeaderOptionsFlow
from .helpers import (
    DEFAULT_OPENAI_SETUP_MODEL as DEFAULT_OPENAI_SETUP_MODEL,
    AzureEnvironmentConflict,
    ProviderEndpointError,
    api_provider_from_data,
    configured_api_provider,
    connection_options,
    get_authenticated_client,
    is_native_openai_connection,
    new_agent_options as _new_agent_options,
    provider_label,
    resolve_provider_endpoint,
    save_explicit_apim_provider,
    valid_model_id,
)
from .model_capabilities import (
    ModelCapabilityError,
    get_model_capabilities,
    model_capability_snapshot,
    parameter_is_allowed,
    recommended_reasoning_effort,
    select_api_path,
    service_tiers_for_api,
)
from .model_catalog import catalog_generation
from .operational_errors import log_handled_failure
from .provider_credentials import (
    ProviderAgentError,
    ProviderChange,
    ProviderChangeConflict,
    ProviderCommitError,
    commit_provider_update,
    require_current_provider,
)
from .provider_errors import (
    classify_config_provider_error,
    current_authentication_rejection,
    provider_log_remediation,
)
from .provider_setup import SetupChecks
from .request import (
    BasicProviderSettingError,
    capability_model_identity,
    request_model_capabilities,
)
from .skills import SkillManager

_LOGGER = logging.getLogger(__name__)

_CONF_PROVIDER_ADVANCED = "advanced_provider_settings"


def _provider_selector() -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(value=option["key"], label=option["label"])
                for option in API_PROVIDERS
            ],
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_NAME): str,
        vol.Required(CONF_API_PROVIDER, default=DEFAULT_API_PROVIDER): SelectSelector(
            SelectSelectorConfig(
                options=["openai", "compatible", "azure"],
                translation_key="setup_provider",
                mode=SelectSelectorMode.DROPDOWN,
            )
        ),
    },
    # Older/in-progress flows can still submit the former one-step provider
    # fields. ALLOW_EXTRA accepts those values without rendering them in the
    # provider-first form.
    extra=vol.ALLOW_EXTRA,
)

LEGACY_STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_NAME, default="ChatGPT"): str,
        vol.Required(CONF_API_KEY): str,
        vol.Optional(CONF_BASE_URL): str,
        vol.Optional(CONF_API_VERSION): str,
        vol.Optional(CONF_ORGANIZATION): str,
        vol.Optional(
            CONF_SKIP_AUTHENTICATION, default=DEFAULT_SKIP_AUTHENTICATION
        ): bool,
        vol.Optional(
            CONF_API_PROVIDER, default=DEFAULT_API_PROVIDER
        ): _provider_selector(),
    }
)

STEP_OPENAI_CREDENTIALS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_API_KEY): str,
        vol.Optional(_CONF_PROVIDER_ADVANCED, default=False): BooleanSelector(),
    }
)

STEP_OPENAI_ADVANCED_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_API_KEY): str,
        vol.Optional(CONF_BASE_URL): str,
        vol.Optional(CONF_ORGANIZATION): str,
        vol.Optional(
            CONF_SKIP_AUTHENTICATION, default=DEFAULT_SKIP_AUTHENTICATION
        ): BooleanSelector(),
    }
)

STEP_AZURE_CREDENTIALS_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_API_KEY): str,
        vol.Required(CONF_BASE_URL): str,
        vol.Optional(CONF_API_VERSION): str,
        vol.Optional(
            CONF_SKIP_AUTHENTICATION, default=DEFAULT_SKIP_AUTHENTICATION
        ): BooleanSelector(),
    }
)


class ExtendedOpenAIOptionsFlow(HeaderOptionsFlow):
    """Native integration UI for agent testing and management-panel discovery."""

    _test_report: str = ""

    def _agent_options(self) -> list[SelectOptionDict]:
        return [
            SelectOptionDict(value=subentry.subentry_id, label=subentry.title)
            for subentry in self.config_entry.subentries.values()
            if subentry.subentry_type == "conversation"
        ]

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show integration-owned management actions."""
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "test_agent",
                "manage_memory",
                "manage_knowledge",
                "repeat_protection",
                "review_repeat",
                "custom_headers",
            ],
        )

    _repeat_snapshot: dict[str, Any]
    _repeat_choices: set[str]

    async def async_step_repeat_protection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Only change the selected actions on this connection."""
        from .repeat_protection import CHOICES

        entry = self.config_entry
        if user_input is not None:
            if dict(entry.options) != self._repeat_snapshot:
                return self.async_abort(reason="options_changed")
            return self.async_create_entry(
                title="",
                data={
                    **entry.options,
                    **{
                        key: user_input[key]
                        for key in (name.replace(".", "_") for name in CHOICES)
                    },
                },
            )
        self._repeat_snapshot = dict(entry.options)
        return self.async_show_form(
            step_id="repeat_protection",
            data_schema=schema_for_ha(
                vol.Schema(
                    {
                        vol.Required(
                            key, default=entry.options.get(key) is True
                        ): BooleanSelector()
                        for key in (name.replace(".", "_") for name in CHOICES)
                    }
                )
            ),
        )

    async def async_step_review_repeat(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """An approval cannot itself execute the held action."""
        import asyncio

        from .repeat_protection import approve, pending

        entry = self.config_entry
        if user_input is not None:
            token = user_input["operation"]
            if (
                user_input["approve"]
                and token in self._repeat_choices
                and approve(self.hass, entry.entry_id, token)
            ):
                return self.async_abort(reason="repeat_approved")
            return self.async_abort(reason="repeat_not_approved")
        choices: list[SelectOptionDict] = []
        now = asyncio.get_running_loop().time()
        for item in pending(self.hass, entry.entry_id):
            child = entry.subentries.get(item.agent)
            if child is None:
                continue
            label = f"{child.title} ({item.agent}) · {item.operation} · {', '.join(item.targets)} · {item.caller} · {max(0, int(item.expires - now))} s"
            choices.append(SelectOptionDict(value=item.token, label=label))
        if not choices:
            return self.async_abort(reason="no_repeats")
        self._repeat_choices = {choice["value"] for choice in choices}
        return self.async_show_form(
            step_id="review_repeat",
            data_schema=schema_for_ha(
                vol.Schema(
                    {
                        vol.Required("operation"): SelectSelector(
                            SelectSelectorConfig(
                                options=choices, mode=SelectSelectorMode.DROPDOWN
                            )
                        ),
                        vol.Required("approve", default=False): BooleanSelector(),
                    }
                )
            ),
        )

    async def async_step_manage_memory(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Point users to the authenticated memory management panel."""
        if user_input is not None:
            return await self.async_step_init()
        return self.async_show_form(
            step_id="manage_memory",
            data_schema=schema_for_ha(
                vol.Schema(
                    {
                        vol.Optional(
                            "panel_path",
                            default="/extended-openai/data-memory/memories",
                        ): TextSelector(TextSelectorConfig(read_only=True))
                    }
                )
            ),
        )

    async def async_step_manage_knowledge(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Point users to the authenticated Knowledge Library panel."""
        if user_input is not None:
            return await self.async_step_init()
        return self.async_show_form(
            step_id="manage_knowledge",
            data_schema=schema_for_ha(
                vol.Schema(
                    {
                        vol.Optional(
                            "panel_path",
                            default="/extended-openai/data-memory/knowledge",
                        ): TextSelector(TextSelectorConfig(read_only=True))
                    }
                )
            ),
        )

    async def async_step_test_agent(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select and safely test a configured conversation agent."""
        if user_input is not None:
            subentry = self.config_entry.subentries[user_input["agent_id"]]
            self._test_report = (
                await async_test_agent(self.hass, self.config_entry, subentry)
            ).as_text()
            return await self.async_step_test_result()
        return self.async_show_form(
            step_id="test_agent",
            data_schema=schema_for_ha(
                vol.Schema(
                    {
                        vol.Required("agent_id"): SelectSelector(
                            SelectSelectorConfig(
                                options=self._agent_options(),
                                mode=SelectSelectorMode.DROPDOWN,
                            )
                        )
                    }
                )
            ),
        )

    async def async_step_test_result(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Display the structured test result without changing configuration."""
        if user_input is not None:
            return await self.async_step_init()
        return self.async_show_form(
            step_id="test_result",
            data_schema=schema_for_ha(
                vol.Schema(
                    {
                        vol.Optional("report", default=self._test_report): TextSelector(
                            TextSelectorConfig(multiline=True, read_only=True)
                        )
                    }
                )
            ),
        )


DEFAULT_CONF_FUNCTION_TOOLS_STR = yaml.dump(
    DEFAULT_CONF_FUNCTION_TOOLS, sort_keys=False
)

DEFAULT_OPTIONS = types.MappingProxyType(agent_config_defaults())


def _ai_task_display_reasoning_effort(
    chat_model: str,
    options: dict[str, Any],
    *,
    reconfigure: bool,
    metadata: dict[str, Any] | None = None,
) -> str | None:
    """Return the reasoning effort that should drive the AI Task advanced form."""
    recommended = (
        metadata.get("recommended_profile", {}).get("reasoning_effort")
        if metadata is not None
        else recommended_reasoning_effort(chat_model)
    )
    if not reconfigure:
        return recommended
    if str(options.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL)) != chat_model:
        return recommended
    saved = options.get(CONF_REASONING_EFFORT)
    efforts = (
        metadata if metadata is not None else get_model_capabilities(chat_model)
    )["reasoning"]["efforts"]
    if saved is not None and str(saved) in efforts:
        return str(saved)
    return recommended


async def validate_input(
    hass: HomeAssistant, data: dict[str, Any], *, listed_models: list[str] | None = None
) -> AsyncOpenAI:
    """Validate a complete provider configuration before creating the entry."""
    api_key = data[CONF_API_KEY]
    api_version = data.get(CONF_API_VERSION)
    organization = data.get(CONF_ORGANIZATION)
    skip_authentication = data.get(CONF_SKIP_AUTHENTICATION, False)
    api_provider, base_url = resolve_provider_endpoint(
        configured_api_provider(data), data.get(CONF_BASE_URL), api_version
    )
    if api_provider == "azure":
        data[CONF_API_PROVIDER] = api_provider

    if data.get(CONF_BASE_URL) == "":
        data.pop(CONF_BASE_URL)

    setup = connection_options(data)
    if listed_models is not None:
        setup["listed_models"] = listed_models
    return await get_authenticated_client(
        hass=hass,
        api_key=api_key,
        base_url=base_url,
        api_version=api_version,
        organization=organization,
        api_provider=configured_api_provider(data) or api_provider,
        skip_authentication=skip_authentication,
        **setup,
    )


_OPENAI_FORM_PLACEHOLDERS = {
    "openai_credentials": {
        "api_key_guide_url": (
            "https://conorod1992.github.io/extended_openai_conversation/"
            "getting-started/api-key/"
        ),
        "openai_api_keys_url": "https://platform.openai.com/api-keys",
    },
    "openai_advanced": {"openai_base_url": DEFAULT_CONF_BASE_URL},
}


def _review_connection(data: dict[str, Any]) -> str:
    """Resolve locally; only an unambiguous origin may reach a Markdown label."""
    save_explicit_apim_provider(data)
    provider, url = resolve_provider_endpoint(
        configured_api_provider(data), data[CONF_BASE_URL], data.get(CONF_API_VERSION)
    )
    # This flow deliberately requires an explicit endpoint. An omitted URL
    # must not silently switch a gateway to an SDK/environment default.
    if not url or provider != data[CONF_API_PROVIDER]:
        raise ProviderEndpointError("Check the provider and endpoint")
    endpoint = urlsplit(url)
    if (
        endpoint.username is not None
        or endpoint.fragment
        or not re.fullmatch(r"[a-zA-Z0-9._:\[\]-]+", endpoint.netloc)
    ):
        raise ProviderEndpointError("Check the provider URL")
    return f"{endpoint.scheme}://{endpoint.netloc}"


def _setup_origin(data: dict[str, Any]) -> str:
    """Reject resource URLs before sending a key or attempting a model list."""
    origin = _review_connection(data)
    if is_native_openai_connection(data) or urlsplit(data[CONF_BASE_URL]).path.rstrip(
        "/"
    ).lower().endswith(("/chat/completions", "/responses", "/models")):
        raise ProviderEndpointError("Enter the base URL for this provider")
    return origin


def _create_initial_agents(
    flow: ExtendedOpenAIConversationConfigFlow, data: dict[str, Any], client: Any
) -> ConfigFlowResult:
    if not data.get(CONF_NAME):
        data[CONF_NAME] = (
            provider_label(data) if CONF_SETUP_MODEL in data else "ChatGPT"
        )
    return flow.async_create_entry(
        title=data.get(CONF_NAME, DEFAULT_NAME),
        data=data,
        subentries=[
            {
                "subentry_type": "conversation",
                "data": _new_agent_options(
                    agent_config_defaults(new_assistant=True), data, client=client
                ),
                "title": DEFAULT_CONVERSATION_NAME,
                "unique_id": None,
            },
            {
                "subentry_type": "ai_task_data",
                "data": _new_agent_options(
                    DEFAULT_AI_TASK_OPTIONS, data, client=client
                ),
                "title": DEFAULT_AI_TASK_NAME,
                "unique_id": None,
            },
        ],
    )


class ExtendedOpenAIConversationConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for OpenAI Conversation."""

    VERSION = CONFIG_ENTRY_VERSION
    _reauth_entry: ConfigEntry | None = None
    _reauth_data: dict[str, Any]
    _provider_change: ProviderChange
    _connection: dict[str, Any]
    _origin: str
    _setup_data: dict[str, Any] | None = None
    _candidates: list[str]
    _setup_client: Any
    _checks: SetupChecks | None = None
    _checking = False
    _closed = False

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the integration management flow."""
        return ExtendedOpenAIOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the provider before showing provider-specific credentials."""
        if user_input is None:
            return self.async_show_form(
                step_id="user",
                data_schema=schema_for_ha(STEP_USER_DATA_SCHEMA),
                last_step=False,
            )

        # Keep accepting the old one-step payload for in-progress/restored flows and
        # callers that still submit credentials directly.
        if CONF_API_KEY in user_input:
            legacy_data = dict(LEGACY_STEP_USER_DATA_SCHEMA(dict(user_input)))
            if CONF_API_PROVIDER in user_input:
                save_explicit_apim_provider(legacy_data)
            return (
                await ExtendedOpenAIConversationConfigFlow._async_finish_initial_setup(
                    self, legacy_data, "user", LEGACY_STEP_USER_DATA_SCHEMA
                )
            )

        provider = user_input.get(CONF_API_PROVIDER, DEFAULT_API_PROVIDER)
        self._setup_data = {
            CONF_NAME: user_input.get(CONF_NAME, "").strip(),
            CONF_API_PROVIDER: "openai" if provider == "compatible" else provider,
        }
        if provider == "compatible":
            return await self.async_step_compatible_endpoint()
        if provider == "azure":
            return await self.async_step_azure_credentials()
        return await self.async_step_openai_credentials()

    async def async_step_compatible_endpoint(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Review the origin locally before asking for a server-specific key."""
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**(self._setup_data or {}), **user_input}
            try:
                self._origin = _setup_origin(data)
            except ProviderEndpointError:
                errors[CONF_BASE_URL] = "setup_base_url"
            else:
                self._setup_data = data
                return await self.async_step_compatible_credentials()
        return self.async_show_form(
            step_id="compatible_endpoint",
            last_step=False,
            errors=errors,
            description_placeholders={"example_url": "http://server.local:11434/v1"},
            data_schema=self.add_suggested_values_to_schema(
                schema_for_ha(vol.Schema({vol.Required(CONF_BASE_URL): str})),
                user_input or {},
            ),
        )

    def _compatible_credentials_form(self, errors: dict[str, str]) -> ConfigFlowResult:
        data = self._setup_data or {}
        return self.async_show_form(
            step_id="compatible_credentials",
            last_step=False,
            description_placeholders={"origin": self._origin},
            data_schema=schema_for_ha(
                vol.Schema(
                    {
                        vol.Optional(CONF_API_KEY): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.PASSWORD)
                        ),
                        vol.Optional(
                            "list_models",
                            default=not data.get(CONF_SKIP_AUTHENTICATION),
                        ): BooleanSelector(),
                        vol.Optional(
                            CONF_COMPATIBLE_REPLIES,
                            default=data.get(CONF_COMPATIBLE_REPLIES, True),
                        ): BooleanSelector(),
                    }
                )
            ),
            errors=errors,
        )

    async def async_step_compatible_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """An explicit placeholder prevents accidental SDK environment key fallback."""
        if user_input is None:
            return self._compatible_credentials_form({})
        data = {
            **(self._setup_data or {}),
            CONF_SKIP_AUTHENTICATION: not user_input["list_models"],
            CONF_COMPATIBLE_REPLIES: user_input[CONF_COMPATIBLE_REPLIES],
        }
        self._setup_data = data
        return await self._async_finish_initial_setup(
            {
                **data,
                CONF_API_KEY: user_input.get(CONF_API_KEY, "").strip()
                or "local-no-key",
            },
            "compatible_credentials",
            vol.Schema({}),
        )

    async def async_step_setup_model(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the exact model and API. No model request without a fresh opt-in."""
        data = dict(self._setup_data or {})
        azure = data[CONF_API_PROVIDER] == "azure"
        field = "deployment" if azure else CONF_CHAT_MODEL
        errors: dict[str, str] = {}
        model = dict(data.get(CONF_SETUP_MODEL, {}))
        if user_input is not None:
            model = {
                CONF_CHAT_MODEL: user_input[field],
                CONF_API_MODE: user_input[CONF_API_MODE],
            }
            if azure and user_input.get("azure_model"):
                model["azure_model"] = user_input["azure_model"]
                if not valid_model_id(model["azure_model"]):
                    errors["azure_model"] = "setup_model_id"
            if not valid_model_id(model[CONF_CHAT_MODEL]):
                errors[field] = "setup_model_id"
            if self._checking:
                errors["base"] = "setup_pending"
            if not errors:
                data[CONF_SETUP_MODEL] = model
                data.pop(CONF_SETUP_CHECK, None)
                checks = self._checks = SetupChecks(
                    self._setup_client, catalog_generation()
                )
                self._checking = True
                try:
                    error = await checks.async_check(
                        data,
                        text=user_input["test_reply"],
                        tools=user_input["test_tools"],
                    )
                finally:
                    self._checking = False
                if checks is not self._checks or checks.stale():
                    return self.async_abort(reason="provider_changed")
                if not error:
                    self._setup_data = data
                    return await self.async_step_setup_review()
                errors["base"] = error

        fields: dict[Any, Any] = {}
        if azure:
            fields[vol.Required(field)] = str
            fields[vol.Optional("azure_model")] = str
        elif self._candidates:
            # HA otherwise selects the first option of a required dropdown,
            # which may be an embedding model or a more expensive deployment.
            fields[vol.Required(field, default="")] = SelectSelector(
                SelectSelectorConfig(
                    options=self._candidates,
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
            if len(self._candidates) == 1:
                model.setdefault(field, self._candidates[0])
        else:
            fields[vol.Required(field)] = str
        fields[vol.Required(CONF_API_MODE, default=API_MODE_CHAT_COMPLETIONS)] = (
            SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=item["key"], label=item["label"])
                        for item in API_MODE_OPTIONS[1:]
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        )
        for choice in ("test_reply", "test_tools"):
            fields[vol.Optional(choice, default=False)] = BooleanSelector()
        if azure and CONF_CHAT_MODEL in model:
            model[field] = model.pop(CONF_CHAT_MODEL)
        return self.async_show_form(
            step_id="setup_model",
            last_step=False,
            errors=errors,
            description_placeholders={"origin": self._origin},
            data_schema=self.add_suggested_values_to_schema(
                schema_for_ha(vol.Schema(fields)), model
            ),
        )

    async def async_step_setup_review(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show exactly what was tested and what will remain disabled."""
        data = self._setup_data or {}
        if self._checks is None or self._checks.stale():
            return self.async_abort(reason="provider_changed")
        if user_input is not None:
            if user_input["decision"] == "edit":
                return await self.async_step_setup_model()
            if user_input["decision"] == "connection":
                self._setup_client = self._setup_data = self._checks = None
                return await self.async_step_user()
            return _create_initial_agents(self, data, self._setup_client)
        model = data[CONF_SETUP_MODEL]
        verified = data.get(CONF_SETUP_CHECK, {})
        return self.async_show_form(
            step_id=(
                "setup_review"
                + ("_reply" if verified.get("text") else "")
                + ("_tools" if verified.get("tools") else "")
            ),
            last_step=True,
            description_placeholders={
                "origin": self._origin,
                "model": model[CONF_CHAT_MODEL],
                "mode": "Chat Completions"
                if model[CONF_API_MODE] == API_MODE_CHAT_COMPLETIONS
                else "Responses",
            },
            data_schema=schema_for_ha(
                vol.Schema(
                    {
                        vol.Required("decision", default="save"): SelectSelector(
                            SelectSelectorConfig(
                                options=["save", "edit", "connection"],
                                translation_key="setup_decision",
                                mode=SelectSelectorMode.LIST,
                            )
                        ),
                    }
                )
            ),
        )

    # The HA client chooses the language. Each outcome needs its own
    # translated description, while the review action is always the same.
    async_step_setup_review_reply = async_step_setup_review
    async_step_setup_review_tools = async_step_setup_review
    async_step_setup_review_reply_tools = async_step_setup_review

    async def async_step_openai_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the only credential most OpenAI users need."""
        if self._setup_data is None:
            return await self.async_step_user()

        if user_input is None:
            return self.async_show_form(
                step_id="openai_credentials",
                data_schema=schema_for_ha(STEP_OPENAI_CREDENTIALS_SCHEMA),
                description_placeholders=dict(
                    _OPENAI_FORM_PLACEHOLDERS["openai_credentials"]
                ),
            )

        submitted = dict(user_input)
        show_advanced = bool(submitted.pop(_CONF_PROVIDER_ADVANCED, False))
        self._setup_data = {**self._setup_data, **submitted}
        if show_advanced:
            return await self.async_step_openai_advanced()
        return await self._async_finish_initial_setup(
            dict(self._setup_data),
            "openai_credentials",
            STEP_OPENAI_CREDENTIALS_SCHEMA,
        )

    async def async_step_openai_advanced(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect optional OpenAI-compatible endpoint settings."""
        if self._setup_data is None:
            return await self.async_step_user()

        if user_input is None:
            return self.async_show_form(
                step_id="openai_advanced",
                data_schema=schema_for_ha(STEP_OPENAI_ADVANCED_SCHEMA),
                description_placeholders=dict(
                    _OPENAI_FORM_PLACEHOLDERS["openai_advanced"]
                ),
            )

        data = {**self._setup_data, **user_input}
        save_explicit_apim_provider(data)
        return await self._async_finish_initial_setup(
            data,
            "openai_advanced",
            STEP_OPENAI_ADVANCED_SCHEMA,
        )

    async def async_step_azure_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect Azure-specific endpoint credentials."""
        if self._setup_data is None:
            return await self.async_step_user()

        if user_input is None:
            return self.async_show_form(
                step_id="azure_credentials",
                last_step=False,
                data_schema=schema_for_ha(STEP_AZURE_CREDENTIALS_SCHEMA),
            )

        data = {**self._setup_data, **user_input}
        return await self._async_finish_initial_setup(
            data,
            "azure_credentials",
            STEP_AZURE_CREDENTIALS_SCHEMA,
        )

    async def _async_finish_initial_setup(
        self,
        data: dict[str, Any],
        step_id: str,
        data_schema: vol.Schema,
    ) -> ConfigFlowResult:
        """Validate provider settings and create the parent plus default agents."""
        display_values = dict(data)
        errors: dict[str, str] = {}
        try:
            guided = step_id != "user" and not is_native_openai_connection(data)
            self._candidates = []
            if guided:
                # Pin the effective destination, including an SDK environment
                # override. Never carry a default OpenAI key to a new host.
                data[CONF_BASE_URL] = data.get(CONF_BASE_URL) or os.getenv(
                    "OPENAI_BASE_URL"
                )
                self._origin = _setup_origin(data)
                data[CONF_CONNECTION_HEADERS_ONLY] = True
                if data[CONF_API_PROVIDER] != "azure":
                    data.setdefault(CONF_COMPATIBLE_REPLIES, True)
                    if step_id == "openai_credentials" or (
                        step_id == "openai_advanced"
                        and data[CONF_API_KEY]
                        == (self._setup_data or {}).get(CONF_API_KEY)
                    ):
                        data.pop(CONF_API_KEY)
                        self._setup_data = data
                        return await self.async_step_compatible_credentials()
            client = await validate_input(
                self.hass, data, listed_models=self._candidates if guided else None
            )
        except AzureEnvironmentConflict:
            errors["base"] = "setup_azure_environment"
        except ProviderEndpointError:
            errors["base"] = "invalid_provider_endpoint"
        except OpenAIError as err:
            log_handled_failure(
                _LOGGER,
                "Provider validation failed. " + provider_log_remediation(err),
                err,
            )
            errors["base"] = classify_config_provider_error(err)
        except Exception as err:  # pylint: disable=broad-except
            log_handled_failure(
                _LOGGER, "Unexpected provider validation failure stage=setup", err
            )
            errors["base"] = "unknown"
        else:
            if guided:
                if self._closed:
                    return self.async_abort(reason="provider_changed")
                self._setup_data = data
                self._setup_client = client
                return await self.async_step_setup_model()
            return _create_initial_agents(self, data, client)

        # Rebuild only the displayed retry form; failed values never become
        # setup data. Legacy retries expose the submitted credential fields,
        # preserving the original user step's extra-field policy.
        if step_id == "compatible_credentials":
            if errors["base"] in {"provider_error", "cannot_connect"}:
                errors["base"] = "setup_list_failed"
            return self._compatible_credentials_form(errors)
        retry_schema = self.add_suggested_values_to_schema(
            schema_for_ha(data_schema), display_values
        )
        if step_id == "user":
            retry_schema = retry_schema.extend({}, extra=STEP_USER_DATA_SCHEMA.extra)
        placeholders = _OPENAI_FORM_PLACEHOLDERS.get(step_id)
        return self.async_show_form(
            step_id=step_id,
            data_schema=retry_schema,
            errors=errors,
            description_placeholders=dict(placeholders) if placeholders else None,
        )

    @callback
    def async_remove(self) -> None:
        """Closing the HA dialog can race an outstanding provider probe."""
        self._closed = True
        self._setup_data = None
        self._setup_client = None
        if self._checks is not None:
            self._checks.cancelled = True
        if (change := getattr(self, "_provider_change", None)) is not None:
            change.cancelled = True
        self._reauth_entry = None

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect a replacement connection without disclosing saved settings."""
        errors: dict[str, str] = {}
        if user_input is None:
            entry_id = self.context["entry_id"]
            entry = self.hass.config_entries.async_get_entry(entry_id)
            if entry is None or entry.domain != DOMAIN:
                return self.async_abort(reason="reauth_failed")
            self._provider_change = ProviderChange(entry, entry_id)
        change = self._provider_change
        try:
            change.require_current(self.hass)
        except ProviderChangeConflict:
            return self.async_abort(reason="provider_changed")
        if user_input is not None:
            # A provider change replaces the entire connection. In particular,
            # don't carry a key, organisation or dated version to another host.
            replacement = dict(user_input)
            clear_headers = replacement.pop("clear_custom_headers", False)
            candidate = {**change.original, **replacement}
            if clear_headers is True:
                candidate.pop(CONF_CUSTOM_HTTP_HEADERS, None)
            candidate.pop(CONF_API_KEY, None)
            candidate.pop(CONF_COMPATIBLE_REPLIES, None)
            for key in (CONF_API_VERSION, CONF_ORGANIZATION):
                if not user_input.get(key):
                    candidate.pop(key, None)
            try:
                self._origin = _review_connection(candidate)
            except ProviderEndpointError:
                errors["base"] = "invalid_reconfigure_endpoint"
            else:
                if CONF_CUSTOM_HTTP_HEADERS in candidate and not bound_to_destination(
                    candidate
                ):
                    errors["base"] = "header_destination"
                elif masks_api_key(candidate):
                    errors["base"] = "header_masks_key"
                else:
                    self._connection = candidate
                    return await self.async_step_reconfigure_confirm()
        provider = api_provider_from_data(change.original)
        extra: dict[Any, Any] = {}
        if CONF_CUSTOM_HTTP_HEADERS in change.original:
            extra[vol.Optional("clear_custom_headers", default=False)] = (
                BooleanSelector()
            )
        return self.async_show_form(
            step_id="reconfigure",
            last_step=False,
            description_placeholders={"openai_base_url": DEFAULT_CONF_BASE_URL},
            data_schema=schema_for_ha(
                vol.Schema(
                    {
                        vol.Required(
                            CONF_API_PROVIDER, default=provider
                        ): _provider_selector(),
                        vol.Required(CONF_BASE_URL): str,
                        vol.Optional(CONF_API_VERSION): str,
                        vol.Optional(CONF_ORGANIZATION): str,
                        **extra,
                        vol.Optional(
                            CONF_SKIP_AUTHENTICATION, default=False
                        ): BooleanSelector(),
                    }
                )
            ),
            errors=errors,
        )

    async def async_step_reconfigure_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Require a fresh key and explicit approval before contacting this host."""
        change = self._provider_change
        confirm = (
            "confirm_without_probe"
            if self._connection[CONF_SKIP_AUTHENTICATION]
            else "confirm"
        )
        errors: dict[str, str] = {}
        compatible = self._connection[
            CONF_API_PROVIDER
        ] == "openai" and not is_native_openai_connection(self._connection)
        if user_input is not None:
            key = user_input[CONF_API_KEY]
            if not user_input[confirm]:
                errors[confirm] = "confirmation_required"
            elif not key.strip():
                errors[CONF_API_KEY] = "invalid_auth"
            else:
                user_id = self.context.get("user_id")
                try:
                    if user_input.get(CONF_CONNECTION_HEADERS_ONLY):
                        self._connection[CONF_CONNECTION_HEADERS_ONLY] = True
                    elif not change.original.get(CONF_CONNECTION_HEADERS_ONLY):
                        self._connection.pop(CONF_CONNECTION_HEADERS_ONLY, None)
                    if compatible and user_input.get(CONF_COMPATIBLE_REPLIES):
                        self._connection[CONF_COMPATIBLE_REPLIES] = True
                    else:
                        self._connection.pop(CONF_COMPATIBLE_REPLIES, None)
                    await change.async_apply(
                        self.hass,
                        {**self._connection, CONF_API_KEY: key},
                        authenticate=get_authenticated_client,
                        user_id=user_id if isinstance(user_id, str) else None,
                    )
                except ProviderAgentError as err:
                    return self.async_abort(
                        reason="provider_incompatible",
                        description_placeholders={"agent": err.agent_title},
                    )
                except ProviderCommitError:
                    return self.async_abort(reason="provider_update_uncertain")
                except ProviderChangeConflict:
                    return self.async_abort(reason="provider_changed")
                except AzureEnvironmentConflict:
                    errors["base"] = "setup_azure_environment"
                except OpenAIError as err:
                    errors["base"] = classify_config_provider_error(err)
                except Exception as err:
                    log_handled_failure(
                        _LOGGER, "Provider reconfiguration validation failed", err
                    )
                    errors["base"] = "unknown"
                else:
                    return self.async_abort(reason="provider_updated")
        fields: dict[Any, Any] = {
            vol.Required(CONF_API_KEY): TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            )
        }
        if compatible:
            fields[
                vol.Optional(
                    CONF_COMPATIBLE_REPLIES,
                    default=change.original.get(CONF_COMPATIBLE_REPLIES, False),
                )
            ] = BooleanSelector()
        if not change.original.get(CONF_CONNECTION_HEADERS_ONLY):
            from .connection_review import new_destination

            fields[
                vol.Optional(
                    CONF_CONNECTION_HEADERS_ONLY,
                    default=new_destination(
                        change.original, self._connection[CONF_BASE_URL]
                    ),
                )
            ] = BooleanSelector()
        fields[vol.Required(confirm, default=False)] = BooleanSelector()
        return self.async_show_form(
            step_id="reconfigure_confirm",
            last_step=True,
            description_placeholders={
                "origin": self._origin,
                "count": str(len(change.children)),
            },
            data_schema=schema_for_ha(vol.Schema(fields)),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Prompt for a replacement credential while preserving provider settings."""
        self._reauth_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        if self._reauth_entry is None or self._reauth_entry.domain != DOMAIN:
            return self.async_abort(reason="reauth_failed")
        self._reauth_data = dict(self._reauth_entry.data)
        if masks_api_key(self._reauth_data):
            return self.async_abort(reason="header_masks_key")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate and store a replacement API credential."""
        if self._reauth_entry is None:
            return self.async_abort(reason="reauth_failed")
        errors: dict[str, str] = {}
        if user_input is not None and not user_input[CONF_API_KEY].strip():
            errors[CONF_API_KEY] = "invalid_auth"
        elif user_input is not None:
            entry = self._reauth_entry
            try:
                require_current_provider(
                    self.hass, entry, entry.entry_id, self._reauth_data
                )
            except ProviderChangeConflict:
                return self.async_abort(reason="provider_changed")
            updated = {**self._reauth_data, CONF_API_KEY: user_input[CONF_API_KEY]}
            rejection = current_authentication_rejection(self.hass, entry)
            try:
                await validate_input(self.hass, updated)
            except ProviderEndpointError:
                errors["base"] = "invalid_provider_endpoint"
            except OpenAIError as err:
                log_handled_failure(
                    _LOGGER,
                    "Provider reauthentication failed. "
                    + provider_log_remediation(err),
                    err,
                )
                errors["base"] = classify_config_provider_error(err)
            except Exception as err:
                log_handled_failure(
                    _LOGGER,
                    "Unexpected provider validation failure stage=reauthentication",
                    err,
                )
                errors["base"] = "unknown"
            else:
                if self._reauth_entry is not entry:
                    return self.async_abort(reason="provider_changed")
                try:
                    require_current_provider(
                        self.hass, entry, entry.entry_id, self._reauth_data
                    )
                    commit_provider_update(
                        self.hass,
                        entry,
                        updated,
                        retry_unchanged=True,
                        observed_rejection=rejection,
                    )
                except ProviderChangeConflict:
                    errors["base"] = "config_changed"
                except ProviderCommitError:
                    return self.async_abort(reason="provider_update_uncertain")
                else:
                    return self.async_abort(reason="reauth_successful")
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=schema_for_ha(vol.Schema({vol.Required(CONF_API_KEY): str})),
            errors=errors,
        )

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Return subentries supported by this integration."""
        return {
            "conversation": ExtendedOpenAISubentryFlowHandler,
            "ai_task_data": ExtendedOpenAIAITaskSubentryFlowHandler,
        }


class ExtendedOpenAISubentryFlowHandler(ConfigSubentryFlow):
    """Flow for managing OpenAI subentries."""

    options: dict[str, Any]
    _available_skills: list[dict[str, Any]] | None = None

    @property
    def _is_new(self) -> bool:
        """Return if this is a new subentry."""
        return self.source == "user"

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add a subentry."""
        self.options = _new_agent_options(
            agent_config_defaults(new_assistant=True),
            self._get_entry().data,
            client=getattr(self._get_entry(), "runtime_data", None),
        )
        return await self.async_step_init()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Handle reconfiguration of a subentry."""
        # This flow only points at the management panel. Do not validate or rewrite
        # existing agent data here: legacy/custom Function Tools must not prevent
        # the lifecycle UI from opening, and this screen never saves those fields.
        self.options = dict(self._get_reconfigure_subentry().data)
        return await self.async_step_init()

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Manage the options."""
        # Keep native HA flows focused on lifecycle. Detailed behaviour is edited
        # in the full-width integration panel, which writes this same subentry.
        if self._get_entry().state != ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")

        errors: dict[str, str] = {}
        if user_input is not None:
            if not self._is_new:
                return self.async_abort(reason="agent_configuration_managed_in_panel")
            requested_title = user_input.get(CONF_NAME, DEFAULT_CONVERSATION_NAME)
            if isinstance(requested_title, str) and not requested_title.strip():
                requested_title = DEFAULT_CONVERSATION_NAME
            try:
                title = validate_agent_title(requested_title)
            except AgentConfigError:
                errors[CONF_NAME] = "invalid_name"
            else:
                initial = dict(self.options)
                initial[CONF_SKILLS] = [
                    skill["name"] for skill in await self._async_get_skills()
                ]
                return self.async_create_entry(
                    title=title,
                    data=normalize_agent_config(initial),
                )

        if self._is_new:
            return self.async_show_form(
                step_id="init",
                errors=errors,
                data_schema=schema_for_ha(
                    vol.Schema(
                        {
                            vol.Required(
                                CONF_NAME, default=DEFAULT_CONVERSATION_NAME
                            ): str
                        }
                    )
                ),
            )
        return self.async_show_form(
            step_id="init",
            data_schema=schema_for_ha(
                vol.Schema(
                    {
                        vol.Optional(
                            "management_panel",
                            default="Extended OpenAI",
                        ): TextSelector(TextSelectorConfig(read_only=True))
                    }
                )
            ),
        )

    async def _async_get_skills(self) -> list[dict[str, Any]]:
        """Load available skills using SkillManager."""
        try:
            skill_manager = await SkillManager.async_get_instance(self.hass)
        except Exception as err:
            log_handled_failure(
                _LOGGER,
                "Skills could not be loaded for the new assistant. Check the "
                "Skills recovery files and select Skills after recovery.",
                err,
            )
            return []
        return [
            {
                "name": skill.name,
                "description": skill.description,
            }
            for skill in skill_manager.get_all_skills()
        ]


def _ai_task_form_fields(schema: dict[Any, Any], *, create: bool) -> dict[Any, Any]:
    """Suggest defaults without turning omitted reconfigure fields into edits."""
    if create:
        return schema
    fields = {}
    for marker, validator in schema.items():
        if isinstance(marker, vol.Optional):
            description = dict(marker.description or {})
            if marker.schema in {CONF_TEMPERATURE, CONF_TOP_P}:
                # HA populates an optional NumberSelector with its minimum
                # when neither a suggestion nor a default is present. A blank
                # suggestion represents the *unset* setting; the frontend
                # omits it on submit, while saved values are applied below.
                description["suggested_value"] = ""
            elif callable(marker.default):
                description.setdefault("suggested_value", marker.default())
            marker = vol.Optional(marker.schema, description=description)
        fields[marker] = validator
    return fields


# The HA native flow omits empty strings. Explicit clear controls distinguish
# deletion from untouched/hidden fields, which must remain lossless.
_AI_TASK_CLEAR_FIELDS = {
    "clear_azure_model": "azure_model",
    "clear_temperature": CONF_TEMPERATURE,
    "clear_top_p": CONF_TOP_P,
}


def _ai_task_apply_form_edits(
    original: dict[str, Any], submission: dict[str, Any]
) -> tuple[dict[str, Any], set[str], dict[str, Any]]:
    """Resolve explicit field deletions without projecting form-only controls."""
    edits = {
        key: value
        for key, value in submission.items()
        if key not in _AI_TASK_CLEAR_FIELDS
    }
    cleared = {
        field
        for control, field in _AI_TASK_CLEAR_FIELDS.items()
        if submission.get(control) is True
    }
    candidate = {**original, **edits}
    for field in cleared:
        candidate.pop(field, None)
    return candidate, cleared, edits


def _ai_task_basic_error(err: HomeAssistantError) -> bool:
    return isinstance(err, BasicProviderSettingError) or (
        isinstance(err, AgentConfigError)
        and err.field in {CONF_MAX_TOKENS, CONF_PROVIDER_TIMEOUT}
    )


def _ai_task_clean_sampling(
    saved: Mapping[str, Any],
    candidate: dict[str, Any],
    entry_data: Mapping[str, Any],
    *,
    creation: bool,
    submitted: Collection[str] = (),
) -> set[str]:
    """Clean changed routes and reject incompatible sampling submitted by a form."""
    model = capability_model_identity(candidate, entry_data)
    metadata = request_model_capabilities(candidate, entry_data)
    recommended = metadata.get("recommended_profile", {}).get("reasoning_effort")
    effort = candidate.get(CONF_REASONING_EFFORT)
    if effort is None:
        effort = recommended
    previous_effort = saved.get(CONF_REASONING_EFFORT)
    if previous_effort is None:
        previous_effort = recommended
    route_changed = (
        creation
        or model != capability_model_identity(saved, entry_data)
        or effort != previous_effort
    )
    with model_capability_snapshot(model, metadata):
        removed = {
            parameter
            for parameter in (CONF_TEMPERATURE, CONF_TOP_P)
            if parameter in candidate
            and (route_changed or parameter in submitted)
            and not parameter_is_allowed(model, parameter, effort)
        }
    for parameter in removed:
        candidate.pop(parameter)
    return removed


def _ai_task_edit_conflict(
    flow: ExtendedOpenAIAITaskSubentryFlowHandler, submitted: dict[str, Any]
) -> SubentryFlowResult | None:
    """Keep the draft visible when a concurrent native editor saved first.

    HA replaces the data mapping on the same subentry object. Compare the
    original values as well as the identity, without invalidating the form
    for an unrelated sibling update. Both submit paths are synchronous from
    this check through validation and the corresponding HA update.
    """
    source = getattr(flow, "_edit_source", None)
    if source is None:
        return None
    original, provider = source
    try:
        entry = flow._get_entry()
    except UnknownEntry:
        return flow.async_abort(reason="entry_not_loaded")
    current = entry.subentries.get(original.subentry_id)
    if (
        current is not None
        and current is original
        and current.data == flow.options
        and entry.data == provider
        and entry.state == ConfigEntryState.LOADED
    ):
        return None
    # Keep the original schema. Rebuilding it against the *new* provider
    # could hide a selector the user was editing.
    step = flow.cur_step
    assert step is not None
    schema = step["data_schema"]
    assert schema is not None
    return flow.async_show_form(
        step_id=step["step_id"],
        data_schema=flow.add_suggested_values_to_schema(schema, submitted),
        errors={"base": "task_changed"},
    )


class ExtendedOpenAIAITaskSubentryFlowHandler(ConfigSubentryFlow):
    """Flow for managing AI Task subentries."""

    options: dict[str, Any]
    _edit_source: tuple[ConfigSubentry, Mapping[str, Any]] | None = None
    _temp_data: dict[str, Any] | None = None
    _editing_advanced_draft = False

    @property
    def _is_new(self) -> bool:
        """Return if this is a new subentry."""
        return self.source == "user"

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Add a subentry."""
        self.options = _new_agent_options(
            DEFAULT_AI_TASK_OPTIONS,
            self._get_entry().data,
            client=getattr(self._get_entry(), "runtime_data", None),
        )
        return await self.async_step_init()

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Handle reconfiguration of a subentry."""
        task = self._get_reconfigure_subentry()
        self._edit_source = (task, self._get_entry().data)
        self.options = dict(task.data)
        return await self.async_step_init()

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None, *, advanced_error: str = ""
    ) -> SubentryFlowResult:
        """Manage the AI Task Basic options."""
        if user_input is not None and (
            conflict := _ai_task_edit_conflict(self, user_input)
        ):
            return conflict
        errors: dict[str, str] = {"base": "invalid_request"} if advanced_error else {}
        validation_error = advanced_error
        draft = (
            (self._temp_data or {})
            if getattr(self, "_editing_advanced_draft", False)
            else {}
        )
        form_values = {**self.options, **draft}
        # Abort if entry is not loaded
        if self._get_entry().state != ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")

        if user_input is not None:
            submitted = {**draft, **user_input}
            candidate, _, _ = _ai_task_apply_form_edits(self.options, submitted)
            previous, _, _ = _ai_task_apply_form_edits(self.options, draft)
            entry_data = self._get_entry().data
            model_changed = capability_model_identity(
                candidate, entry_data
            ) != capability_model_identity(previous, entry_data)
            if model_changed:
                candidate[CONF_REASONING_EFFORT] = (
                    request_model_capabilities(candidate, entry_data)
                    .get("recommended_profile", {})
                    .get("reasoning_effort")
                )
            advanced = user_input.get(CONF_ADVANCED_OPTIONS, False)
            if not advanced:
                _ai_task_clean_sampling(
                    self.options, candidate, entry_data, creation=self._is_new
                )
            from .model_catalog_manager import require_catalogue_publication_complete
            from .request import build_provider_request_snapshot

            try:
                require_catalogue_publication_complete(self.hass)
                build_provider_request_snapshot(
                    candidate, self._get_entry().data, tools_required=False
                )
            except HomeAssistantError as err:
                if not advanced or _ai_task_basic_error(err):
                    errors["base"] = "invalid_request"
                    validation_error = str(err)
                    if self._is_new:
                        # Creation keeps its normalized candidate across retries.
                        self.options = candidate
                        form_values = candidate
                    else:
                        form_values = {**self.options, **submitted}
            else:
                if not advanced:
                    if self._is_new:
                        title = candidate.get(CONF_NAME, DEFAULT_AI_TASK_NAME)
                        candidate.pop(CONF_NAME, None)
                        return self.async_create_entry(title=title, data=candidate)
                    return self.async_update_and_abort(
                        self._get_entry(),
                        self._get_reconfigure_subentry(),
                        data=candidate,
                    )
            if advanced and not errors:
                self._editing_advanced_draft = False
                self._temp_data = submitted
                if model_changed:
                    self._temp_data[CONF_REASONING_EFFORT] = candidate[
                        CONF_REASONING_EFFORT
                    ]
                return await self.async_step_advanced()

        schema: dict[vol.Optional, object] = {}

        if self._is_new:
            schema[vol.Optional(CONF_NAME, default=DEFAULT_AI_TASK_NAME)] = str

        schema.update(
            {
                vol.Optional(
                    CONF_CHAT_MODEL,
                    default=self.options.get(CONF_CHAT_MODEL, DEFAULT_CHAT_MODEL),
                ): str,
                vol.Optional("azure_model", default=""): str,
                **(
                    {
                        vol.Optional(
                            "clear_azure_model", default=False
                        ): BooleanSelector()
                    }
                    if not self._is_new
                    else {}
                ),
                vol.Optional(
                    CONF_API_MODE,
                    default=DEFAULT_API_MODE,
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(value=mode["key"], label=mode["label"])
                            for mode in API_MODE_OPTIONS
                        ],
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_MAX_TOKENS,
                    default=DEFAULT_MAX_TOKENS,
                ): int,
                vol.Optional(
                    CONF_PROVIDER_TIMEOUT,
                    default=DEFAULT_AI_TASK_PROVIDER_TIMEOUT,
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_PROVIDER_TIMEOUT,
                        max=MAX_PROVIDER_TIMEOUT,
                        mode=NumberSelectorMode.BOX,
                        step=1,
                        unit_of_measurement="s",
                    )
                ),
                vol.Optional(
                    CONF_WEB_SEARCH,
                    default=DEFAULT_WEB_SEARCH,
                ): BooleanSelector(),
                vol.Optional(
                    CONF_ADVANCED_OPTIONS,
                    default=DEFAULT_ADVANCED_OPTIONS,
                ): BooleanSelector(),
            }
        )

        return self.async_show_form(
            step_id="init",
            errors=errors,
            description_placeholders={"reason": validation_error},
            data_schema=schema_for_ha(
                self.add_suggested_values_to_schema(
                    schema_for_ha(
                        vol.Schema(_ai_task_form_fields(schema, create=self._is_new))
                    ),
                    form_values,
                )
            ),
        )

    async def async_step_advanced(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Handle advanced model options from exact catalogue capabilities."""
        if user_input is not None and (
            conflict := _ai_task_edit_conflict(self, user_input)
        ):
            return conflict
        errors: dict[str, str] = {}
        validation_error = ""
        effective_options, _, _ = _ai_task_apply_form_edits(
            self.options, self._temp_data or {}
        )
        entry_data = self._get_entry().data
        capability_model = capability_model_identity(effective_options, entry_data)
        metadata = get_model_capabilities(
            capability_model,
            provider=api_provider_from_data(entry_data),
        )
        recommended_effort = metadata.get("recommended_profile", {}).get(
            "reasoning_effort"
        )
        reasoning = metadata["reasoning"]
        api_mode = effective_options.get(CONF_API_MODE, DEFAULT_API_MODE)
        efforts = reasoning.get("by_api", {}).get(api_mode, reasoning)["efforts"]
        if recommended_effort not in efforts:
            recommended_effort = next(iter(efforts), None)
        display_effort = _ai_task_display_reasoning_effort(
            capability_model,
            {**effective_options, CONF_CHAT_MODEL: capability_model},
            reconfigure=True,
            metadata={
                "recommended_profile": {"reasoning_effort": recommended_effort},
                "reasoning": {"efforts": efforts},
            },
        )

        if user_input is not None:
            submitted = {**(self._temp_data or {}), **user_input}
            final_data, cleared, edited = _ai_task_apply_form_edits(
                self.options, submitted
            )
            configured_effort = final_data.get(CONF_REASONING_EFFORT, display_effort)
            if self._is_new:
                final_data[CONF_REASONING_EFFORT] = configured_effort
            effective_effort = (
                str(configured_effort)
                if configured_effort is not None
                else recommended_effort
            )
            removed_sampling = _ai_task_clean_sampling(
                self.options,
                final_data,
                entry_data,
                creation=self._is_new,
                submitted=edited,
            )

            if not self._is_new:
                owned = set(edited) | cleared
                model_changed = capability_model_identity(
                    final_data, entry_data
                ) != capability_model_identity(self.options, entry_data)
                if model_changed:
                    owned.add(CONF_REASONING_EFFORT)
                # Changing the model/effort deliberately clears now-unsupported
                # sampling fields. Other edits preserve their raw presence.
                owned.update(removed_sampling)
                final_data = project_agent_config_fields(
                    self.options, owned, final_data
                )

            from .model_catalog_manager import require_catalogue_publication_complete
            from .request import build_provider_request_snapshot

            try:
                require_catalogue_publication_complete(self.hass)
                build_provider_request_snapshot(
                    final_data, self._get_entry().data, tools_required=False
                )
            except HomeAssistantError as err:
                self._temp_data = submitted
                if _ai_task_basic_error(err):
                    self._editing_advanced_draft = True
                    return await self.async_step_init(advanced_error=str(err))
                errors["base"] = "invalid_request"
                validation_error = str(err)
                # Creation retains its original retry candidate. Reconfigure
                # must keep the saved visible values so a failed reset can be
                # unchecked without adopting an implicit selector default.
                effective_options = (
                    final_data if self._is_new else {**self.options, **edited}
                )
                if effective_effort in efforts:
                    display_effort = effective_effort
            else:
                if self._is_new:
                    title = final_data.get(CONF_NAME, DEFAULT_AI_TASK_NAME)
                    final_data.pop(CONF_NAME, None)
                    return self.async_create_entry(
                        title=title,
                        data=final_data,
                    )
                return self.async_update_and_abort(
                    self._get_entry(),
                    self._get_reconfigure_subentry(),
                    data=final_data,
                )

        schema: dict[Any, Any] = {}
        if parameter_is_allowed(capability_model, CONF_TOP_P, display_effort):
            schema[
                vol.Optional(
                    CONF_TOP_P,
                    default=DEFAULT_TOP_P,
                )
            ] = NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=1,
                    step=0.05,
                    # An unset numeric selector must not display a slider
                    # at its minimum as though it were a saved value.
                    mode=(
                        NumberSelectorMode.BOX
                        if not self._is_new and CONF_TOP_P not in effective_options
                        else NumberSelectorMode.SLIDER
                    ),
                )
            )
            if not self._is_new:
                schema[vol.Optional("clear_top_p", default=False)] = BooleanSelector()

        if parameter_is_allowed(capability_model, CONF_TEMPERATURE, display_effort):
            schema[
                vol.Optional(
                    CONF_TEMPERATURE,
                    default=DEFAULT_TEMPERATURE,
                )
            ] = NumberSelector(
                NumberSelectorConfig(
                    min=0,
                    max=2,
                    step=0.05,
                    mode=(
                        NumberSelectorMode.BOX
                        if not self._is_new
                        and CONF_TEMPERATURE not in effective_options
                        else NumberSelectorMode.SLIDER
                    ),
                )
            )
            if not self._is_new:
                schema[vol.Optional("clear_temperature", default=False)] = (
                    BooleanSelector()
                )

        if efforts:
            default_effort = display_effort or efforts[0]
            schema[
                vol.Optional(
                    CONF_REASONING_EFFORT,
                    default=default_effort,
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=opt, label=opt.capitalize())
                        for opt in efforts
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )

        tier_api = api_mode
        if tier_api == "auto" and "ultrafast" in metadata["service_tiers"]:
            with model_capability_snapshot(capability_model, metadata):
                try:
                    tier_api = select_api_path(
                        capability_model, tier_api, False, display_effort
                    )
                except ModelCapabilityError:
                    # An invalid draft still needs to render for repair.
                    tier_api = None
        supported_tiers = service_tiers_for_api(
            capability_model,
            tier_api or "",
            metadata,
            direct_openai=is_native_openai_connection(entry_data, allow_query=True),
        )
        service_tiers = list(dict.fromkeys([DEFAULT_SERVICE_TIER, *supported_tiers]))
        display_tier = effective_options.get(CONF_SERVICE_TIER, DEFAULT_SERVICE_TIER)
        if display_tier == "ultrafast" and display_tier not in service_tiers:
            # Keep the authored value until the user explicitly repairs it.
            service_tiers.append(display_tier)
        elif display_tier not in service_tiers:
            display_tier = DEFAULT_SERVICE_TIER
        schema[
            vol.Optional(
                CONF_SERVICE_TIER,
                default=display_tier,
            )
        ] = SelectSelector(
            SelectSelectorConfig(
                options=[
                    SelectOptionDict(
                        value=opt,
                        label="Ultrafast (unsupported)"
                        if opt == "ultrafast" and opt not in supported_tiers
                        else opt.capitalize(),
                    )
                    for opt in service_tiers
                ],
                mode=SelectSelectorMode.DROPDOWN,
            )
        )

        schema[
            vol.Optional(
                CONF_SHORTEN_TOOL_CALL_ID,
                default=DEFAULT_SHORTEN_TOOL_CALL_ID,
            )
        ] = BooleanSelector()

        return self.async_show_form(
            step_id="advanced",
            errors=errors,
            description_placeholders={"reason": validation_error},
            data_schema=schema_for_ha(
                self.add_suggested_values_to_schema(
                    schema_for_ha(
                        vol.Schema(_ai_task_form_fields(schema, create=self._is_new))
                    ),
                    {
                        **effective_options,
                        CONF_REASONING_EFFORT: display_effort,
                        CONF_SERVICE_TIER: display_tier,
                        **{
                            control: bool((self._temp_data or {}).get(control))
                            for control in _AI_TASK_CLEAR_FIELDS
                        },
                    },
                )
            ),
        )
