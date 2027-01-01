"""Admin-only draft editor for the shared provider connection."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.http.const import KEY_HASS_USER
from homeassistant.config_entries import ConfigFlowResult, OptionsFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.http import current_request
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import CONF_CONVERSATION_HEADER, CONF_CUSTOM_HTTP_HEADERS as FIELD
from .conversation_header import (
    DEFAULT_NAME,
    configured_name,
    endpoint_id,
    validate_name,
)
from .custom_headers import AUTH, bound_to_destination, checked, destination, validate
from .ha_schema import schema_for_ha
from .provider_credentials import (
    ProviderChange,
    ProviderCommitError,
    commit_provider_update,
)
from .provider_errors import (
    clear_provider_authentication_rejection,
    current_authentication_rejection,
)


class HeaderOptionsFlow(OptionsFlow):
    """Keep passwords server-side until commit, discard or flow expiry."""

    _review: ProviderChange
    _owner: str
    _origin: str
    _endpoint: str
    _conversation: str | None = None
    _saved_conversation: str | None = None
    _draft: dict[str, str]
    _saved: dict[str, str]
    _invalid: bool
    _editing: str | None
    _pending: dict[str, str]
    _tested: bool = False

    def _allowed(self) -> bool:
        request = current_request.get()
        user = request.get(KEY_HASS_USER) if request is not None else None
        if not user or user.is_admin is not True or user.is_active is not True:
            return False
        if not hasattr(self, "_owner"):
            self._owner = user.id
        return bool(user.id == self._owner)

    def _current(self) -> bool:
        if not self._allowed():
            return False
        try:
            self._review.require_current(self.hass)
            return self._origin == destination(
                self._review.original
            ) and self._endpoint == endpoint_id(self._review.original)
        except HomeAssistantError:
            return False

    async def async_step_custom_headers(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if not self._allowed():
            return self.async_abort(reason="header_admin")
        if not hasattr(self, "_review"):
            self._review = ProviderChange(self.config_entry, self.config_entry.entry_id)
            try:
                self._origin = destination(self._review.original)
            except HomeAssistantError:
                return self.async_abort(reason="header_address")
            self._endpoint = endpoint_id(self._review.original)
            self._saved_conversation = configured_name(self._review.original)
            self._conversation = self._saved_conversation
            self._invalid = False
            self._saved = {}
            if FIELD in self._review.original:
                # Removing a stale binding here could reload the old API key
                # against an unreviewed environment URL. Require a fresh key.
                if not bound_to_destination(self._review.original):
                    return self.async_abort(reason="header_address")
                try:
                    self._saved = checked(self._review.original)
                except ValueError:
                    self._invalid = True
            if self._conversation:
                try:
                    validate_name(self._conversation, self._saved)
                except ValueError:
                    self._conversation = None
                    self._invalid = True
            self._draft = dict(self._saved)
            if self._invalid:
                return await self.async_step_header_reset()
        if not self._current():
            return self.async_abort(reason="header_changed")
        actions = ["header_add"]
        if self._draft:
            actions.extend(["header_replace", "header_remove"])
        actions.extend(["conversation_header", "header_test"])
        if self._dirty():
            actions.append("header_save")
        actions.append("header_discard")
        return self.async_show_menu(
            step_id="custom_headers",
            menu_options=actions,
            description_placeholders=self._summary(),
        )

    async def async_step_header_reset(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if not self._current():
            return self.async_abort(reason="header_changed")
        if user_input is not None:
            if user_input["confirm"]:
                return await self.async_step_custom_headers()
            return self.async_abort(reason="header_closed")
        return self.async_show_form(
            step_id="header_reset",
            last_step=False,
            data_schema=schema_for_ha(
                vol.Schema({vol.Required("confirm", default=False): BooleanSelector()})
            ),
        )

    def _dirty(self) -> bool:
        return (
            self._invalid
            or self._draft != self._saved
            or self._conversation != self._saved_conversation
        )

    def _summary(self) -> dict[str, str]:
        return {
            "origin": self._origin,
            "names": ", ".join(sorted(self._draft, key=str.lower)) or "—",
            "conversation": self._conversation or "—",
            "count": str(
                sum(
                    self._draft.get(k) != self._saved.get(k)
                    for k in self._draft.keys() | self._saved.keys()
                )
                + int(self._invalid)
                + int(self._conversation != self._saved_conversation)
            ),
            "auth": ", ".join(name for name in self._draft if name.lower() in AUTH)
            or "—",
            "test": "✓" if self._tested else "—",
        }

    async def async_step_conversation_header(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Review the destination and an opaque conversation header separately."""
        if not self._current():
            return self.async_abort(reason="header_changed")
        errors: dict[str, str] = {}
        enabled = bool(self._conversation)
        name = self._conversation or DEFAULT_NAME
        if user_input is not None:
            enabled = user_input["enabled"]
            name = user_input.get("name", "")
            try:
                if enabled:
                    validate_name(name, self._draft)
            except ValueError as exc:
                errors["base"] = str(exc)
            else:
                self._conversation = name if enabled else None
                self._tested = False
                return await self.async_step_custom_headers()
        return self.async_show_form(
            step_id="conversation_header",
            last_step=False,
            errors=errors,
            description_placeholders={"origin": self._origin},
            data_schema=schema_for_ha(
                vol.Schema(
                    {
                        vol.Required("enabled", default=enabled): BooleanSelector(),
                        vol.Optional("name", default=name): str,
                    }
                )
            ),
        )

    async def async_step_header_add(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        self._editing = None
        return await self.async_step_header_value(user_input)

    async def async_step_header_replace(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._pick("header_replace", user_input)

    async def async_step_header_remove(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._pick("header_remove", user_input)

    async def _pick(self, step: str, data: dict[str, Any] | None) -> ConfigFlowResult:
        if not self._current():
            return self.async_abort(reason="header_changed")
        if data is not None:
            name = data["name"]
            if name not in self._draft:
                return self.async_abort(reason="header_changed")
            if step == "header_remove":
                del self._draft[name]
                self._tested = False
                return await self.async_step_custom_headers()
            self._editing = name
            return await self.async_step_header_value()
        return self.async_show_form(
            step_id=step,
            last_step=False,
            data_schema=schema_for_ha(
                vol.Schema(
                    {
                        vol.Required("name"): SelectSelector(
                            SelectSelectorConfig(
                                options=sorted(self._draft, key=str.lower),
                                mode=SelectSelectorMode.DROPDOWN,
                            )
                        )
                    }
                )
            ),
        )

    async def async_step_header_value(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if not self._current():
            return self.async_abort(reason="header_changed")
        errors: dict[str, str] = {}
        fields: dict[Any, Any] = {}
        if user_input is not None:
            if not user_input.get("name") and not user_input.get("value"):
                return await self.async_step_custom_headers()
            name = self._editing or user_input.get("name", "")
            candidate = dict(self._draft)
            try:
                if not self._editing and name in candidate:
                    raise ValueError("header_duplicate")
                candidate[name] = user_input.get("value", "")
                validate(candidate, True)
                if self._conversation:
                    validate_name(self._conversation, candidate)
            except ValueError as exc:
                errors["base"] = str(exc)
            else:
                if name.lower() in AUTH:
                    self._pending = candidate
                    self._override = name
                    return await self.async_step_header_override()
                self._draft = candidate
                self._tested = False
                return await self.async_step_custom_headers()
        if self._editing is None:
            # Suggest only the public name. A default would prevent clearing
            # both inputs to cancel, and the password must never round-trip.
            description = (
                {"suggested_value": user_input["name"]}
                if user_input and "name" in user_input
                else None
            )
            fields[vol.Optional("name", description=description)] = str
        fields[vol.Optional("value")] = TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        )
        return self.async_show_form(
            step_id="header_value",
            last_step=False,
            errors=errors,
            description_placeholders={
                "name": self._editing or "—",
                "origin": self._origin,
            },
            data_schema=schema_for_ha(vol.Schema(fields)),
        )

    async def async_step_header_override(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if not self._current():
            return self.async_abort(reason="header_changed")
        if user_input is not None:
            if user_input["approve"]:
                self._draft = self._pending
                self._tested = False
            self._pending = {}
            return await self.async_step_custom_headers()
        return self.async_show_form(
            step_id="header_override",
            last_step=False,
            description_placeholders={"name": self._override, "origin": self._origin},
            data_schema=schema_for_ha(
                vol.Schema({vol.Required("approve", default=False): BooleanSelector()})
            ),
        )

    def _candidate(self) -> dict[str, Any]:
        candidate = dict(self._review.original)
        candidate.pop(FIELD, None)
        candidate.pop(CONF_CONVERSATION_HEADER, None)
        if self._conversation:
            candidate[CONF_CONVERSATION_HEADER] = {
                "name": self._conversation,
                "endpoint": self._endpoint,
            }
        if self._draft:
            candidate[FIELD] = {
                "origin": self._origin,
                "headers": dict(self._draft),
                "override": any(key.lower() in AUTH for key in self._draft),
            }
        return candidate

    async def async_step_header_test(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        from .config_flow import validate_input

        if not self._current():
            return self.async_abort(reason="header_changed")
        errors: dict[str, str] = {}
        if user_input is not None:
            if not user_input["confirm"]:
                return await self.async_step_custom_headers()
            self._tested = False
            candidate = self._candidate()
            # A successful unsaved draft says nothing about the live connection.
            rejection = (
                None
                if self._dirty()
                else current_authentication_rejection(self.hass, self.config_entry)
            )
            try:
                await validate_input(
                    self.hass,
                    {**candidate, "skip_authentication": False},
                    listed_models=[],
                )
            except Exception:
                errors["base"] = "header_probe"
            else:
                if not self._current() or self._candidate() != candidate:
                    return self.async_abort(reason="header_changed")
                clear_provider_authentication_rejection(
                    self.hass, self.config_entry, rejection
                )
                self._tested = True
                return await self.async_step_custom_headers()
        return self.async_show_form(
            step_id="header_test",
            last_step=False,
            errors=errors,
            description_placeholders=self._summary(),
            data_schema=schema_for_ha(
                vol.Schema({vol.Required("confirm", default=False): BooleanSelector()})
            ),
        )

    async def async_step_header_save(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if not self._current():
            return self.async_abort(reason="header_changed")
        if user_input is not None:
            if not user_input["confirm"]:
                return await self.async_step_custom_headers()
            try:
                commit_provider_update(
                    self.hass,
                    self.config_entry,
                    self._candidate(),
                    retry_unchanged=False,
                    observed_rejection=None,
                )
            except ProviderCommitError:
                return self.async_abort(reason="header_uncertain")
            return self.async_abort(reason="header_saved")
        return self.async_show_form(
            step_id="header_save",
            last_step=True,
            description_placeholders=self._summary(),
            data_schema=schema_for_ha(
                vol.Schema({vol.Required("confirm", default=False): BooleanSelector()})
            ),
        )

    async def async_step_header_discard(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if not self._dirty():
            return self.async_abort(reason="header_closed")
        if user_input is not None:
            if not user_input["confirm"]:
                return await self.async_step_custom_headers()
            return self.async_abort(reason="header_discarded")
        return self.async_show_form(
            step_id="header_discard",
            last_step=True,
            data_schema=schema_for_ha(
                vol.Schema({vol.Required("confirm", default=False): BooleanSelector()})
            ),
        )
