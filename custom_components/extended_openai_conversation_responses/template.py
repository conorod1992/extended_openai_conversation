"""Template functions for Extended OpenAI Conversation (Responses)."""

from __future__ import annotations

import logging
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any
from weakref import WeakSet, WeakValueDictionary

from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import HomeAssistant
from homeassistant.helpers.template import Template, TemplateEnvironment

from .const import DEFAULT_WORKING_DIRECTORY, DOMAIN
from .delayed_tools import async_setup_delayed_tools
from .helpers import get_exposed_entities
from .skills import SkillManager

if TYPE_CHECKING:
    from collections.abc import Callable

    from .guest_mode import GuestCapabilityPolicy

_LOGGER = logging.getLogger(__name__)

DATA_TEMPLATE_MANAGER = "template_manager"

TEMPLATE_EXTENDED_OPENAI = "extended_openai"
TEMPLATE_GET_ENTITIES = "exposed_entities"
TEMPLATE_WORKING_DIRECTORY = "working_directory"
TEMPLATE_SKILL_DIR = "skill_dir"
_TEMPLATE_LOAD_TAG = re.compile(r"{%[-+]?\s*(?:from|import|include|extends)\b")


def template_loads_other_templates(source: str) -> bool:
    """Identify Jinja statements that can render with their own globals."""
    return bool(_TEMPLATE_LOAD_TAG.search(source))


class EOAITemplate(Template):
    """A private HA template for one render with EOAI's helper."""

    def __init__(
        self, source: str, hass: HomeAssistant, helpers: dict[str, Callable[..., Any]]
    ) -> None:
        super().__init__(source, hass)
        self._helpers = helpers
        self._private_environment: (
            tuple[TemplateEnvironment, TemplateEnvironment] | None
        ) = None

    @property
    def _env(self) -> TemplateEnvironment:
        shared = super()._env
        if (
            self._private_environment is not None
            and self._private_environment[0] is shared
        ):
            return self._private_environment[1]
        # A contextless import resolves globals on its own template. HA still
        # owns the loader, sandbox, RenderInfo and result parsing. Repeated
        # imports in this render share their module as usual.
        environment = shared.overlay()
        environment.globals = {
            **shared.globals,
            TEMPLATE_EXTENDED_OPENAI: self._helpers,
        }
        environment.template_cache = WeakValueDictionary()
        self._private_environment = shared, environment
        return environment


def template_helpers(
    hass: HomeAssistant, *, guest_policy: GuestCapabilityPolicy | None = None
) -> dict[str, Callable[..., Any]]:
    """Provide EOAI's helper namespace with the policy of this render."""
    manager = hass.data.get(DOMAIN, {}).get(DATA_TEMPLATE_MANAGER)
    if not isinstance(manager, ExtendedOpenAITemplateManager):
        manager = ExtendedOpenAITemplateManager(hass)
    helpers = manager._extended_openai.copy()
    if guest_policy is not None:
        helpers[TEMPLATE_GET_ENTITIES] = lambda: _exposed_entities(hass, guest_policy)
    return helpers


def _exposed_entities(
    hass: HomeAssistant, policy: GuestCapabilityPolicy | None
) -> list[dict[str, Any]]:
    entities = get_exposed_entities(hass)
    if policy is not None and policy.guest_active:
        return [
            entity
            for entity in entities
            if policy.allows_entity_read(entity["entity_id"])
        ]
    return entities


async def async_setup_templates(hass: HomeAssistant, entry_id: str) -> bool:
    """Set up template functions for one loaded config entry."""
    # This setup point runs after conversation entities have been forwarded and is
    # integration-global, making it a safe place to recover durable delayed calls.
    await async_setup_delayed_tools(hass)

    domain_data = hass.data.setdefault(DOMAIN, {})
    manager = domain_data.get(DATA_TEMPLATE_MANAGER)
    if manager is None:
        manager = ExtendedOpenAITemplateManager(hass)
        # Publish the manager before setup. The setup coroutine does not yield, so
        # another entry cannot observe a half-installed patch, while an exception
        # can still remove this exact instance below.
        domain_data[DATA_TEMPLATE_MANAGER] = manager
        try:
            await manager.async_setup()
        except BaseException:
            await manager.async_on_unload()
            if domain_data.get(DATA_TEMPLATE_MANAGER) is manager:
                domain_data.pop(DATA_TEMPLATE_MANAGER, None)
            raise
    manager.acquire(entry_id)
    return True


async def async_unload_templates(hass: HomeAssistant, entry_id: str) -> bool:
    """Release template functions after one config entry fully unloaded."""
    domain_data = hass.data.get(DOMAIN, {})
    manager = domain_data.get(DATA_TEMPLATE_MANAGER)
    if manager is None:
        return True

    manager.release(entry_id)
    if manager.in_use:
        return True

    await manager.async_on_unload()
    if domain_data.get(DATA_TEMPLATE_MANAGER) is manager:
        domain_data.pop(DATA_TEMPLATE_MANAGER, None)
    return True


class ExtendedOpenAITemplateManager:
    """Class to manage template functions."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize the template manager."""
        self.hass = hass
        self._extended_openai: dict[str, Callable[..., Any]] = {
            TEMPLATE_GET_ENTITIES: self._get_exposed_entities,
            TEMPLATE_WORKING_DIRECTORY: self._get_working_directory,
            TEMPLATE_SKILL_DIR: self._get_skill_dir,
        }
        self._original_init: Callable[..., None] | None = None
        self._replacement_init: Callable[..., None] | None = None
        self._remove_stop_listener: Callable[[], None] | None = None
        self._environments: WeakSet[TemplateEnvironment] = WeakSet()
        self._entry_ids: set[str] = set()

    @property
    def in_use(self) -> bool:
        """Return whether any successfully loaded config entry still needs globals."""
        return bool(self._entry_ids)

    def acquire(self, entry_id: str) -> None:
        """Track one config entry that completed platform and template setup."""
        self._entry_ids.add(entry_id)

    def release(self, entry_id: str) -> None:
        """Release one config entry only after its platform unload succeeded."""
        self._entry_ids.discard(entry_id)

    def _get_exposed_entities(self) -> list[dict[str, Any]]:
        from .conversation import _ACTIVE_GUEST_POLICY

        return _exposed_entities(self.hass, _ACTIVE_GUEST_POLICY.get())

    def _get_working_directory(self) -> str:
        """Get the absolute working directory path."""
        working_dir = DEFAULT_WORKING_DIRECTORY
        if Path(working_dir).is_absolute():
            return str(Path(working_dir))
        return str(Path(self.hass.config.config_dir) / working_dir)

    def _get_skill_dir(self, name: str) -> str:
        """Get the absolute directory path for a skill by name.

        Args:
            name: The skill name (e.g., 'crypto', 'skill-creator')

        Returns:
            Absolute path to the skill directory

        Raises:
            ValueError: If the skill is not found
        """
        from .skill_runtime_availability import require_selected_skill

        require_selected_skill(name)
        manager = SkillManager._instance
        if manager is None:
            raise ValueError("SkillManager not initialized")
        return str(manager.get_skill_directory(name))

    async def async_setup(self) -> None:
        """Set up the template functions."""
        if self._original_init is not None:
            return
        _LOGGER.debug(
            "Setting up Extended OpenAI Conversation (Responses) template functions"
        )

        # Capture an immutable delegate: a later wrapper may retain ours even
        # after unload, when it must remain a working, inactive pass-through.
        original_init = TemplateEnvironment.__init__
        self._original_init = original_init

        def template_environment_init(
            template_env_self: TemplateEnvironment,
            *args: Any,
            **kwargs: Any,
        ) -> None:
            original_init(template_env_self, *args, **kwargs)
            # HA supports hass as its first positional argument or by keyword.
            # Identify ownership only after the delegate accepted the call; do
            # not bind, rewrite or drop arguments owned by HA/another wrapper.
            environment_hass = kwargs.get("hass", args[0] if args else None)
            if (
                self._replacement_init is template_environment_init
                and environment_hass is self.hass
            ):
                self._register_environment(template_env_self)

        self._replacement_init = template_environment_init
        TemplateEnvironment.__init__ = template_environment_init  # type: ignore[method-assign,assignment]
        for key in (
            "template.environment",
            "template.environment_limited",
            "template.environment_strict",
        ):
            if key in self.hass.data:
                self._register_environment(self.hass.data[key])
        self._remove_stop_listener = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._async_stop
        )

    def _register_environment(self, environment: TemplateEnvironment) -> None:
        """Claim a free legacy alias and track only environments we own."""
        if TEMPLATE_EXTENDED_OPENAI in environment.globals:
            return
        environment.globals[TEMPLATE_EXTENDED_OPENAI] = self._extended_openai
        self._environments.add(environment)

    async def _async_stop(self, _event: Any) -> None:
        """Release process globals even when HA stops without unloading entries."""
        # HA removes a one-shot listener before invoking its callback.
        self._remove_stop_listener = None
        await self.async_on_unload()
        domain_data = self.hass.data.get(DOMAIN, {})
        if domain_data.get(DATA_TEMPLATE_MANAGER) is self:
            domain_data.pop(DATA_TEMPLATE_MANAGER, None)

    async def async_on_unload(self) -> None:
        """Tear down the template functions."""
        _LOGGER.debug(
            "Tearing down Extended OpenAI Conversation (Responses) template functions"
        )

        self._entry_ids.clear()
        if (
            self._original_init is not None
            and TemplateEnvironment.__init__ is self._replacement_init
        ):
            TemplateEnvironment.__init__ = self._original_init  # type: ignore[method-assign]
        self._replacement_init = None
        self._original_init = None
        if self._remove_stop_listener is not None:
            remove_listener = self._remove_stop_listener
            self._remove_stop_listener = None
            remove_listener()
        for environment in self._environments:
            if (
                environment.globals.get(TEMPLATE_EXTENDED_OPENAI)
                is self._extended_openai
            ):
                environment.globals.pop(TEMPLATE_EXTENDED_OPENAI, None)
        self._environments.clear()
