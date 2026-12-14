"""Composite tool for chaining multiple functions."""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from ..composite_scheduling import (
    DEFERRED,
    PREPARED,
    SCHEDULING,
    composite_scheduling_mode,
    deferred_composite_arguments,
)
from ..delayed_authorization import async_recheck_delayed_origin
from ..execution_outcomes import owns_execution_receipts
from ..function_execution import propagate_function_execution_errors
from ..native_action_plan import PreparedNativePlan, prepared_dispatch_plan
from .base import Function, _RuntimeFunctionConfig

if TYPE_CHECKING:
    from ..delayed_tools import FunctionExecutionContext

MAX_COMPOSITE_DEPTH = 32
MAX_COMPOSITE_FUNCTIONS = 256


def _validate_resources(
    config: dict[str, Any], *, require_available: bool = False
) -> None:
    """Bound the tree before recursive schema copying or any side effect."""
    stack: list[tuple[Any, int, frozenset[int]]] = [(config, 0, frozenset())]
    count = 0
    while stack:
        node, depth, ancestors = stack.pop()
        count += 1
        if depth > MAX_COMPOSITE_DEPTH or count > MAX_COMPOSITE_FUNCTIONS:
            raise HomeAssistantError(
                "Composite function exceeds depth/node safety limits (32 levels, 256 functions)"
            )
        if id(node) in ancestors:
            raise HomeAssistantError(
                "Composite function contains a recursive configuration"
            )
        if not isinstance(node, dict):
            continue
        if (
            require_available
            and node.get("type") == "bash"
            and node.get("allow_unsafe_shell") is not True
        ):
            raise HomeAssistantError(
                "Composite contains a Bash function without its required acknowledgement"
            )
        if node.get("type") != "composite":
            continue
        sequence = node.get("sequence", [])
        sequence = sequence if isinstance(sequence, list) else [sequence]
        if sequence:
            if len(sequence) > MAX_COMPOSITE_FUNCTIONS:
                raise HomeAssistantError(
                    "Composite function exceeds depth/node safety limits (32 levels, 256 functions)"
                )
            stack.extend(
                (child, depth + 1, ancestors | {id(node)}) for child in sequence
            )


def composite_backends_available(config: dict[str, Any]) -> bool:
    """Check deterministic backend availability before a composite is advertised."""
    try:
        _validate_resources(config, require_available=True)
    except HomeAssistantError:
        return False
    return True


class CompositeFunction(Function):
    def __init__(self) -> None:
        """Initialize composite tool."""
        super().__init__(
            vol.Schema(
                {
                    vol.Required("sequence"): vol.All(
                        cv.ensure_list,
                        vol.Length(min=1),
                        [self.function_schema],
                    ),
                    vol.Optional(SCHEDULING): dict,
                }
            )
        )

    def validate_schema(self, function_config: dict[str, Any]) -> dict[str, Any]:
        _validate_resources(function_config)
        return super().validate_schema(function_config)

    def function_schema(self, function_config: Any) -> dict[str, Any]:
        """Validate a composite function schema."""
        from . import get_function

        if not isinstance(function_config, dict):
            raise vol.Invalid("expected dictionary")
        if SCHEDULING in function_config and function_config.get("type") == "composite":
            raise vol.Invalid("Only the top-level Composite can declare scheduling")

        function = get_function(function_config["type"])
        nested = deepcopy(function_config)
        response_variable = nested.pop("response_variable", None)
        if "response_variable" in function_config and not isinstance(
            response_variable, str
        ):
            raise vol.Invalid("response_variable must be a string")
        # Use the Function's full validator, including controls enforced outside
        # its underlying HA schema (for example transient Script concurrency).
        try:
            validated = function.validate_schema(nested)
        except HomeAssistantError as err:
            raise vol.Invalid(str(err)) from err
        if response_variable is not None:
            persisted = deepcopy(validated)
            persisted["response_variable"] = response_variable
            validated = _RuntimeFunctionConfig(
                {**validated, "response_variable": response_variable}, persisted
            )
        return validated

    @owns_execution_receipts
    async def execute(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> Any:
        mode = (
            None
            if getattr(llm_context, "legacy_composite", False)
            else composite_scheduling_mode(function_config)
        )
        if mode == PREPARED:
            from . import get_function

            if not isinstance(prepared_dispatch_plan(arguments), PreparedNativePlan):
                raise HomeAssistantError(
                    "Prepared Composite has no validated native plan"
                )
            return await get_function("native").execute(
                hass,
                function_config["sequence"][-1],
                arguments,
                llm_context,
                exposed_entities,
            )
        deferred = mode == DEFERRED or deferred_composite_arguments.get() is arguments
        shared = arguments.copy()
        token = deferred_composite_arguments.set(shared if deferred else None)
        try:
            return await self._async_execute_sequence(
                hass, function_config, shared, llm_context, exposed_entities
            )
        finally:
            deferred_composite_arguments.reset(token)

    async def _async_execute_sequence(
        self,
        hass: HomeAssistant,
        function_config: dict[str, Any],
        new_arguments: dict[str, Any],
        llm_context: FunctionExecutionContext | None,
        exposed_entities: list[dict[str, Any]],
    ) -> Any:
        from . import get_function

        # Preflight every child before allowing any earlier child to execute.
        # Bound the authored tree before deepcopy can recurse into it.
        _validate_resources(function_config, require_available=True)
        function_config = self.validate_schema(deepcopy(function_config))
        sequence = function_config["sequence"]
        if not sequence:
            raise HomeAssistantError(
                "Composite function sequence must contain at least one function"
            )

        result: Any = None

        for index, next_function_config in enumerate(sequence):
            next_function = get_function(next_function_config["type"])
            from ..execution_outcomes import execute_backend, execution_child

            # The alias belongs to this sequence step, not the child backend.
            # A shallow copy retains hydrated Script/Template runtime objects.
            persisted = deepcopy(next_function_config)
            response_variable = persisted.pop("response_variable", None)
            backend_config = _RuntimeFunctionConfig(
                {
                    key: value
                    for key, value in next_function_config.items()
                    if key != "response_variable"
                },
                persisted,
            )
            with propagate_function_execution_errors(), execution_child(index):
                await async_recheck_delayed_origin(hass)
                result = await execute_backend(
                    next_function,
                    hass,
                    backend_config,
                    new_arguments,
                    llm_context,
                    exposed_entities,
                )

            if response_variable:
                new_arguments[response_variable] = result

        return result
