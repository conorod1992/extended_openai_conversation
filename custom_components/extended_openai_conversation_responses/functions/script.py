"""Script tool for Home Assistant script sequences."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from copy import deepcopy
import logging
from typing import TYPE_CHECKING, Any, cast

from homeassistant.components.script import config as script_config
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, TemplateError
from homeassistant.helpers import trace
from homeassistant.helpers.script import Script, async_validate_actions_config

from .. import ha_actions
from ..const import DOMAIN
from ..exceptions import EffectOutcomeUnknown
from ..execution_outcomes import execution_refused
from ..ha_permissions import ActionAuthorizationError
from ..script_lifecycle import async_cleanup_script, async_run_script
from ..script_structure import iter_unvalidated_script_actions
from ..template_diagnostics import private_template_diagnostics
from .base import Function, copy_runtime_function_config

if TYPE_CHECKING:
    from ..delayed_tools import DelayedExecutionContext, FunctionExecutionContext

_LOGGER = logging.getLogger(__name__)


def _reject_device_actions(sequence: Any) -> None:
    """Device handlers may bypass services; reject them before any script runs.

    Walk only action containers, never similarly named fields in service data.
    Accept HA's single-action shorthand while inspecting unvalidated config too.
    """
    for action in iter_unvalidated_script_actions(sequence):
        if "device_id" in action and "condition" not in action:
            raise HomeAssistantError(
                "Script Functions do not support device actions because their "
                "entity permissions cannot be enforced. Use a service action instead."
            )


class _AuthorizedScriptServices:
    """Apply EOAI policy only to calls made by this Script and its nested runners."""

    def __init__(
        self,
        hass: HomeAssistant,
        function: Function | None,
        exposed_entities: list[dict[str, Any]],
        internal_services: frozenset[tuple[str, str]] = frozenset(),
        authorize_action: Callable[[Mapping[str, Any]], None] | None = None,
        *,
        delayed: bool = False,
        accepted_power_command: Callable[[str | None], None] | None = None,
    ) -> None:
        self._hass = hass
        self._function = function
        self._exposed_entities = exposed_entities
        self._internal_services = internal_services
        self._authorize_action = authorize_action
        self._delayed = delayed
        self._accepted_power_command = accepted_power_command
        self.effect_outcome_unknown = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._hass.services, name)

    async def async_call(
        self,
        domain: str,
        service: str,
        service_data: Any = None,
        blocking: bool = False,
        context: Any = None,
        target: Any = None,
        return_response: bool = False,
    ) -> Any:
        # Internal rule guards/dispatchers enforce their own active-execution policy.
        targets = set()
        try:
            if (domain, service) not in self._internal_services:
                targets = await ha_actions.async_authorize_ha_action(
                    self._hass,
                    domain,
                    service,
                    data=service_data,
                    target=target,
                    context=context,
                )
            if self._function is not None:
                self._function.validate_entity_ids(
                    self._hass,
                    sorted(targets),
                    self._exposed_entities,
                    require_available=ha_actions.action_requires_available_entities(
                        domain, service
                    ),
                )
        except HomeAssistantError as err:
            if self._delayed:
                execution_refused()
            if self._function is None and isinstance(err, ActionAuthorizationError):
                # Like a Guest denial, a Request Rule authorization refusal
                # must abort even inside a continue_on_error sequence.
                raise TemplateError(err) from err
            raise

        def recheck_rule() -> None:
            if self._authorize_action is not None:
                self._authorize_action(
                    {
                        "action": f"{domain}.{service}",
                        "data": service_data or {},
                        "target": target or {},
                    }
                )

        # Check rendered inputs before HA schema preparation and again at
        # submission. Internal services perform their own final authorization.
        recheck_rule()
        # Preserve HA's response variables, blocking and cancellation semantics.
        kwargs = {
            "service_data": service_data or {},
            "blocking": blocking,
            "context": context,
            "return_response": return_response,
        }
        if target is not None:
            kwargs["target"] = target
        if (domain, service) in self._internal_services:
            return await self._hass.services.async_call(domain, service, **kwargs)
        try:
            return await ha_actions.async_dispatch_ha_service(
                self._hass,
                domain,
                service,
                kwargs,
                recheck_rule=recheck_rule if self._function is None else None,
                accepted_power_command=self._accepted_power_command,
            )
        except ActionAuthorizationError as err:
            if self._function is None:
                raise TemplateError(err) from err
            raise
        except EffectOutcomeUnknown:
            self.effect_outcome_unknown = True
            raise


class _AuthorizedDelayedScriptBus:
    """Keep live access checks next to HA's synchronous event submission."""

    def __init__(
        self,
        hass: HomeAssistant,
        delayed: DelayedExecutionContext,
    ) -> None:
        self._hass = hass
        self._delayed = delayed

    def __getattr__(self, name: str) -> Any:
        return getattr(self._hass.bus, name)

    def _require_active_origin(self) -> None:
        try:
            self._delayed.require_current_access()
        except HomeAssistantError:
            execution_refused()
            raise
        user_id = self._delayed.context.user_id
        if user_id is None:
            return
        # HA Script cannot await inside EventBus.async_fire_internal. Read the
        # same live in-memory mapping as HA's async auth lookup. A cached User
        # can remain active after removal from that mapping.
        store = getattr(self._hass.auth, "_store", None)
        users = getattr(store, "_users", None)
        user = users.get(user_id) if isinstance(users, Mapping) else None
        if getattr(user, "is_active", False) is not True:
            execution_refused()
            raise HomeAssistantError(
                "Scheduled Action originating user is no longer active"
            )

    def async_fire_internal(self, *args: Any, **kwargs: Any) -> None:
        self._require_active_origin()
        self._hass.bus.async_fire_internal(*args, **kwargs)

    def async_fire(self, *args: Any, **kwargs: Any) -> None:
        self._require_active_origin()
        self._hass.bus.async_fire(*args, **kwargs)


class _AuthorizedScriptHass:
    """A Script-local view of HA's services and event bus."""

    def __init__(
        self,
        hass: HomeAssistant,
        function: Function | None,
        exposed_entities: list[dict[str, Any]],
        internal_services: frozenset[tuple[str, str]] = frozenset(),
        authorize_action: Callable[[Mapping[str, Any]], None] | None = None,
        *,
        delayed: DelayedExecutionContext | None = None,
        accepted_power_command: Callable[[str | None], None] | None = None,
    ) -> None:
        self._hass = hass
        self.services = _AuthorizedScriptServices(
            hass,
            function,
            exposed_entities,
            internal_services,
            authorize_action,
            delayed=delayed is not None,
            accepted_power_command=accepted_power_command,
        )
        if delayed is not None:
            self.bus = _AuthorizedDelayedScriptBus(hass, delayed)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._hass, name)


class ScriptFunction(Function):
    def __init__(self) -> None:
        """Initialize script tool."""
        super().__init__(script_config.SCRIPT_ENTITY_SCHEMA)

    def validate_schema(self, function_config: dict[str, Any]) -> dict[str, Any]:
        """Reject controls that a transient per-invocation runner cannot honor."""
        # Runtime HA defaults are not administrator-authored concurrency controls.
        # Its persistence-safe copy recovers the original source configuration.
        function_config = deepcopy(function_config)
        if any(key in function_config for key in ("mode", "max", "max_exceeded")):
            raise HomeAssistantError(
                "Script Functions do not support mode, max or max_exceeded. "
                "Use a Home Assistant script entity for shared concurrency controls."
            )
        validated = super().validate_schema(function_config)
        _reject_device_actions(validated["sequence"])
        return validated

    @private_template_diagnostics
    async def execute(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> Any:
        # SCRIPT_ENTITY_SCHEMA performs the static validation and template hydration
        # used by Home Assistant scripts. Complete the normal script-loading contract
        # here with HA-aware validation for dynamic actions such as device actions,
        # conditions, triggers, and nested sequences. Validate an isolated runtime-safe
        # copy because Home Assistant may normalize the sequence in place.
        _reject_device_actions(function_config["sequence"])
        sequence = await async_validate_actions_config(
            hass,
            copy_runtime_function_config(function_config["sequence"]),
        )
        from ..delayed_tools import DelayedExecutionContext

        delayed_context = (
            llm_context if isinstance(llm_context, DelayedExecutionContext) else None
        )
        if delayed_context is not None:
            if delayed_context.function_type == "script":
                await delayed_context.async_require_active_origin(hass)
            else:
                await delayed_context.async_require_active_user(hass)
        script_hass = _AuthorizedScriptHass(
            hass,
            self,
            exposed_entities,
            delayed=delayed_context,
        )
        script = Script(
            cast(HomeAssistant, script_hass),
            sequence,
            DOMAIN,
            DOMAIN,
            running_description=f"[{DOMAIN}] function",
            logger=_LOGGER,
            variables=function_config.get("variables"),
        )

        context = llm_context.context if llm_context else None
        cancelled = failed = False
        try:
            # Own the transient runner's outcome without overwriting an enclosing
            # Request Rule's trace, stop reason, variables, or breakpoint identity.
            with ExitStack() as scope:
                outcome = trace.StopReason()
                scope.callback(trace.trace_cv.reset, trace.trace_cv.set({}))
                scope.callback(
                    trace.trace_stack_cv.reset, trace.trace_stack_cv.set(None)
                )
                scope.callback(
                    trace.trace_path_stack_cv.reset, trace.trace_path_stack_cv.set(None)
                )
                scope.callback(trace.variables_cv.reset, trace.variables_cv.set(None))
                scope.callback(trace.trace_id_cv.reset, trace.trace_id_cv.set(None))
                scope.callback(
                    trace.script_execution_cv.reset,
                    trace.script_execution_cv.set(outcome),
                )
                result = await async_run_script(
                    script, run_variables=arguments, context=context
                )
                if result is None or outcome.script_execution == "cancelled":
                    raise HomeAssistantError("Script Function did not complete")
                # HA can recover from the step error without settling its effect.
                if script_hass.services.effect_outcome_unknown:
                    raise EffectOutcomeUnknown()
                if outcome.script_execution == "aborted":
                    # HA deliberately treats a false top-level condition as a
                    # normal stop. Native aborts (timeout/error stop/missing stop
                    # response) instead retain an error on the terminal step.
                    native_trace = trace.trace_get(clear=False) or {}
                    roots = [int(path) for path in native_trace if path.isdecimal()]
                    terminal = max(roots) if roots else None
                    last = (
                        native_trace[str(terminal)][-1].as_dict()
                        if terminal is not None
                        else {}
                    )
                    deliberate_condition = (
                        terminal is not None
                        and "condition" in sequence[terminal]
                        and last.get("result", {}).get("result") is False
                        and "error" not in last
                        and "template_errors" not in last
                    )
                    if not deliberate_condition:
                        raise HomeAssistantError(
                            "Script Function aborted before completion"
                        )
                return result.variables.get("_function_result", "Success")
        except asyncio.CancelledError:
            cancelled = True
            raise
        except BaseException as error:
            failed = True
            if (
                isinstance(error, Exception)
                and not isinstance(error, EffectOutcomeUnknown)
                and script_hass.services.effect_outcome_unknown
            ):
                raise EffectOutcomeUnknown() from None
            raise
        finally:
            await async_cleanup_script(script, cancelled=cancelled, failed=failed)
