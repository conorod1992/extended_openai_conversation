"""The exceptions used by Extended OpenAI Conversation (Responses)."""

from homeassistant.exceptions import HomeAssistantError


class DuplicateMemoryEdit(ValueError):
    """A Management edit would duplicate another memory in its destination."""


class EntityNotFound(HomeAssistantError):
    """When referenced entity not found."""

    def __init__(self, entity_id: str) -> None:
        """Initialize error."""
        super().__init__(self, f"entity {entity_id} not found")
        self.entity_id = entity_id

    def __str__(self) -> str:
        """Return string representation."""
        return f"Unable to find entity {self.entity_id}"


class EntityNotExposed(HomeAssistantError):
    """When referenced entity not exposed."""

    def __init__(self, entity_id: str, reason: str = "exposure") -> None:
        """Initialize error."""
        super().__init__(self, f"entity {entity_id} not exposed")
        self.entity_id = entity_id
        self.reason = reason

    def __str__(self) -> str:
        """Return string representation."""
        if self.reason == "invalid_target":
            return "An entity target is invalid. Use a fully qualified entity ID."
        if self.reason == "permission":
            return (
                "The Home Assistant user does not have permission to access this "
                "entity. Ask a Home Assistant administrator to review user permissions."
            )
        if self.reason == "policy":
            return (
                "Entity access is denied by the current Function Tool access policy. "
                "Review this assistant's Guest Mode and tool access settings."
            )
        return (
            f"Entity {self.entity_id} is not exposed to Assist. Review Settings > "
            "Voice assistants > Expose in Home Assistant."
        )


class CallServiceError(HomeAssistantError):
    """Error during service calling"""

    def __init__(self, domain: str, service: str, data: object) -> None:
        """Initialize error."""
        super().__init__(
            self,
            f"unable to call service {domain}.{service} with data {data}. One of 'entity_id', 'area_id', or 'device_id' is required",
        )
        self.domain = domain
        self.service = service
        self.data = data

    def __str__(self) -> str:
        """Return string representation."""
        return f"unable to call service {self.domain}.{self.service} with data {self.data}. One of 'entity_id', 'area_id', or 'device_id' is required"


class FunctionNotFound(HomeAssistantError):
    """When referenced function not found."""

    def __init__(self, function: str) -> None:
        """Initialize error."""
        super().__init__(self, f"function '{function}' does not exist")
        self.function = function

    def __str__(self) -> str:
        """Return string representation."""
        return f"function '{self.function}' does not exist"


class NativeNotFound(HomeAssistantError):
    """When native function not found."""

    def __init__(self, name: str) -> None:
        """Initialize error."""
        super().__init__(self, f"native function '{name}' does not exist")
        self.name = name

    def __str__(self) -> str:
        """Return string representation."""
        return f"native function '{self.name}' does not exist"


class FunctionLoadFailed(HomeAssistantError):
    """When function load failed."""

    def __init__(self) -> None:
        """Initialize error."""
        super().__init__(
            self,
            "Unable to assemble Function Tools. Enable Home Assistant debug logging "
            "for Extended OpenAI to investigate the internal failure.",
        )

    def __str__(self) -> str:
        """Return string representation."""
        return (
            "Unable to assemble Function Tools. Enable Home Assistant debug logging "
            "for Extended OpenAI to investigate the internal failure."
        )


class ParseArgumentsFailed(HomeAssistantError):
    """When parse arguments failed."""

    def __init__(self, arguments: str) -> None:
        """Initialize error."""
        super().__init__(
            self,
            "The provider returned malformed or unparseable tool-call arguments.",
        )
        self.arguments = arguments

    def __str__(self) -> str:
        """Return string representation."""
        return "The provider returned malformed or unparseable tool-call arguments."


class FunctionResponseParseError(HomeAssistantError):
    """A backend response cannot be safely interpreted as a Function result."""


class EffectResultUnavailable(FunctionResponseParseError):
    """The producer confirmed completion before result processing failed."""

    def __init__(self, detail: str) -> None:
        super().__init__(f"{detail}. Check the actual result before retrying.")


class SQLiteResultValueError(HomeAssistantError):
    """A read-only SQLite result cannot be represented faithfully in JSON."""

    def __init__(self) -> None:
        super().__init__("SQLite result contains a non-finite number")


class SQLiteDeadlineExceeded(HomeAssistantError):
    """A read-only SQLite query exceeded its configured execution deadline."""


class SQLiteResultLimitExceeded(HomeAssistantError):
    """A SQLite query would return more rows or bytes than configured."""


class StructuredOutputsUnavailable(HomeAssistantError):
    """The effective provider model cannot accept a native output schema."""


class FunctionValidationInfrastructureError(HomeAssistantError):
    """When local Function Tool validation cannot complete safely."""


class ReadOnlyDenied(HomeAssistantError):
    """A deliberate assistant restriction, with a message suitable for Assist."""


class TokenLengthExceededError(HomeAssistantError):
    """Provider reported a length ceiling, with or without a configured cap."""

    def __init__(self, token: int | None, *, partial_answer: str = "") -> None:
        """Retain the effective request limit, if one was actually sent."""
        self.token = token
        self.partial_answer = partial_answer
        super().__init__(str(self))

    def __str__(self) -> str:
        """Avoid quoting a numeric limit if the request contained none."""
        limit = f" ({self.token} tokens)" if self.token is not None else ""
        return (
            f"Maximum response length{limit} reached. Increase Maximum "
            "response length in this assistant's Extended OpenAI configuration, "
            "or ask for a shorter response."
        )


class EffectReplayBlocked(HomeAssistantError):
    """A recovery guard stopped execution before a prior effect could repeat."""


class RepeatedRuleCommand(EffectReplayBlocked):
    """The model requested a command the local rule already handed to HA."""

    def __init__(self) -> None:
        super().__init__("I stopped the AI from repeating that command.")


class NestedConversationRejected(HomeAssistantError):
    """A nested request was refused before it could enter its parent conversation."""


class EffectOutcomeUnknown(HomeAssistantError):
    """An attempted effect could not be confirmed."""

    def __init__(self, detail: str = "", *, lookup_failed: bool = False) -> None:
        self.reported = False
        self.lookup_failed = lookup_failed
        message = (
            "I couldn't retrieve the data from Home Assistant. Check for earlier changes before retrying."
            if lookup_failed
            else "The action may have taken effect. Check the result before retrying."
        )
        super().__init__(f"{detail}. {message}" if detail else message)


class InvalidFunction(HomeAssistantError):
    """When function validation failed."""

    def __init__(self, function_name: str) -> None:
        """Initialize error."""
        super().__init__(
            self,
            f"failed to validate function `{function_name}`",
        )
        self.function_name = function_name

    def __str__(self) -> str:
        """Return string representation."""
        return f"failed to validate function `{self.function_name}` ({self.__cause__})"
