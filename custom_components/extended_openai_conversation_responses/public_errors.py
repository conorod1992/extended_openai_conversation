"""Public errors must not contain backend configuration or template source."""

from enum import Enum
from http import HTTPStatus

from homeassistant.exceptions import HomeAssistantError, TemplateError

from .const import (
    CONF_CURRENT_DATETIME_TEMPLATE,
    CONF_EXPOSED_ENTITIES_TEMPLATE,
    CONF_PROMPT,
)
from .exceptions import (
    EffectOutcomeUnknown,
    EffectReplayBlocked,
    EffectResultUnavailable,
    EntityNotExposed,
    FunctionResponseParseError,
    FunctionValidationInfrastructureError,
    RepeatedRuleCommand,
    SQLiteDeadlineExceeded,
    SQLiteResultLimitExceeded,
    SQLiteResultValueError,
    TokenLengthExceededError,
)


class AssistantPromptError(TemplateError):
    """Source-free failure identifying the assistant setting that needs review."""

    def __init__(self, field: str, *, invalid_type: bool = False) -> None:
        label = {
            CONF_PROMPT: "System prompt",
            CONF_CURRENT_DATETIME_TEMPLATE: "Current date/time format",
            CONF_EXPOSED_ENTITIES_TEMPLATE: "Device context format",
        }[field]
        reason = "must be text" if invalid_type else "could not render"
        super().__init__(f"{label} {reason}. Review this setting in Management.")


class SanitizedTemplateError(HomeAssistantError):
    """Safe feedback for a template failure, including strict execution paths."""

    def __init__(self) -> None:
        super().__init__(
            "Template rendering failed. Check the tool template and argument types."
        )


class SanitizedBackendError(HomeAssistantError):
    """A backend failed; its arbitrary exception payload is private."""

    def __init__(self) -> None:
        super().__init__(
            "Function execution failed. Check the tool configuration and permissions."
        )
        self.reported = False
        self.native_action_refused = False


_INCOMPLETE_VALIDATION = (
    "Could not finish checking the Function Tool. "
    "Check the tool definition and system load before retrying."
)


class RepeatProblem(Enum):
    """Fixed guidance for a refused native action. Never include service data."""

    CALLER = "Repeat protection needs a signed-in caller and a specific assistant and action. Use Home Assistant directly."
    TARGETS = "Choose specific entities for this protected action."
    CHANGED = (
        "Repeat held because a target changed. Check the devices and wait one minute."
    )
    REVIEW = "Repeat held. An administrator can review it in Extended OpenAI → Configure → Review repeated action. Retry after approval or wait one minute."
    ARGUMENTS = "Repeat held. This action has additional arguments. Check the result in Home Assistant and wait one minute."
    BUSY = "Repeat protection is busy. Check the result and retry in one minute."


class RepeatRefusal(HomeAssistantError):
    """A repeat guard stopped this dispatch before the service ran."""

    def __init__(self, problem: RepeatProblem) -> None:
        self.problem = problem
        super().__init__(problem.value)


class RecorderProblem(Enum):
    """Fixed explanations with no IDs, private metadata or driver diagnostics."""

    UNAVAILABLE = "Recorder is unavailable. Check that the Home Assistant Recorder integration is loaded."
    HISTORY_READ = "History is temporarily unavailable"
    STATISTICS_READ = "Statistics are temporarily unavailable"
    UNIT_CLASS = (
        "A requested unit class does not match these statistics. "
        "Omit units to use Home Assistant display units."
    )
    CHANGED = (
        "Statistics settings changed during the read. Request the measurements again."
    )
    WINDOW = "Statistics window exceeds the supported local dates."
    LIMIT = (
        "Recorder result exceeds the row or byte safety budget. Request fewer IDs, "
        "a shorter time range, or a coarser statistics period. No partial result was returned."
    )
    WORK_LIMIT = (
        "Recorder statistics aggregation exceeds the row or byte safety budget. "
        "Request fewer IDs or fewer calendar periods. Day, week, month and year "
        "queries expand to whole calendar periods. No partial result was returned."
    )


class RecorderReadError(HomeAssistantError):
    """A read failed without providing a measurement."""

    def __init__(self, problem: RecorderProblem) -> None:
        self.problem = problem
        super().__init__(problem.value)


class AutomationValidationError(HomeAssistantError):
    """The editor could not confirm the proposed automation before a write."""

    def __init__(self) -> None:
        super().__init__(
            "Home Assistant could not validate the automation. Nothing was written. "
            "Check the triggers, conditions, actions and any !secret references."
        )


class InvalidIndirectTarget(HomeAssistantError):
    """Source-free feedback that remains useful through backend sanitization."""

    def __init__(self) -> None:
        super().__init__(
            "area_id, device_id, floor_id and label_id must be a string or list "
            "of strings containing exact, nonblank IDs without surrounding "
            "whitespace or commas; multiple IDs require a list of exact IDs"
        )


class SanitizedUnexpectedBackendError(RuntimeError):
    """Keep unexpected failures propagating without exposing dependency prose."""

    def __init__(self) -> None:
        super().__init__(str(SanitizedBackendError()))


class SanitizedRequestError(HomeAssistantError):
    """Preserve bounded HTTP status information without remote prose."""

    def __init__(self, status: int) -> None:
        message = "REST request failed. Check remote service availability."
        if type(status) is int and 100 <= status <= 599:
            try:
                reason = HTTPStatus(status).phrase
            except ValueError:
                reason = "Unsuccessful response"
            message = f"REST request failed: HTTP {status} {reason}"
        super().__init__(message)


class CrossOriginRedirectBlocked(HomeAssistantError):
    """A Function redirect attempted to change its configured HTTP origin."""

    def __init__(self) -> None:
        super().__init__(
            "Remote request redirected to a different origin. Use the final URL in Capabilities > Function Tools."
        )


class InvalidScrapeSelector(HomeAssistantError):
    """Report a configuration error without revealing the authored selector."""

    def __init__(self) -> None:
        super().__init__(
            "Invalid Scrape CSS selector. Check the selector in Capabilities > Function Tools."
        )


# Exact, locally authored failures only. Do not copy any part of an
# exception into diagnostics, even if its prefix looks familiar.
_LOOKUP_TIMING = "Targetless lookups must run alone and immediately"
_ACTION_REASONS = {
    _LOOKUP_TIMING: "This lookup cannot be scheduled or batched. Request it separately for immediate execution.",
    "Home Assistant service or targets changed after preparation": "The action or its targets changed before dispatch. Review availability and permissions.",
    "A Home Assistant target is no longer available": "A requested target became unavailable. Check device availability and exposure.",
    "Scheduled Action effect or target scope changed": "Scheduled action targets changed. Review the saved schedule and current device assignments.",
    "Scheduled Action native implementation changed": "The scheduled action definition changed. Review the Function Tool and schedule.",
    "Camera access or selection changed. Please ask again.": "Camera access or selection changed. Check the assistant's camera settings.",
    "Unable to read attachment": "The attachment could not be read. Check file availability and access.",
    "Provider API availability changed while preparing attachments; retry the request": "The available API changed during attachment preparation. Check the model and API format.",
}


def action_failure_reason(error: BaseException) -> str | None:
    """Return fixed guidance only for a plain, single-message HA error."""
    if (
        type(error) is HomeAssistantError
        and len(error.args) == 1
        and type(error.args[0]) is str
    ):
        return _ACTION_REASONS.get(error.args[0])
    return None


def safe_operational_explanation(error: BaseException) -> str | None:
    """Project only known error contracts, never arbitrary exception messages."""
    from .action_timing import TimingClarificationRequired
    from .operational_errors import StorageSerializationFailure
    from .persistence_hardening import StorageRepairRequired
    from .skill_resource_limits import MAX_SKILL_METADATA_BYTES, SkillMetadataError

    if reason := action_failure_reason(error):
        return reason
    if type(error) is TimingClarificationRequired:
        return str(TimingClarificationRequired())
    if type(error) is StorageSerializationFailure:
        return "Home Assistant could not encode the storage snapshot. Check the affected configuration before retrying."
    if type(error) is TokenLengthExceededError:
        return str(
            TokenLengthExceededError(error.token if type(error.token) is int else None)
        )
    if type(error) is EntityNotExposed and error.reason in {
        "invalid_target",
        "permission",
        "policy",
    }:
        return str(EntityNotExposed("", error.reason))
    if type(error) is InvalidIndirectTarget:
        return str(InvalidIndirectTarget())
    if type(error) is AutomationValidationError:
        return str(AutomationValidationError())
    if type(error) is FunctionValidationInfrastructureError:
        return _INCOMPLETE_VALIDATION
    if type(error) is RepeatRefusal and type(error.problem) is RepeatProblem:
        return error.problem.value
    if type(error) is RecorderReadError and type(error.problem) is RecorderProblem:
        return error.problem.value
    if type(error) is InvalidScrapeSelector:
        return str(InvalidScrapeSelector())
    if type(error) is CrossOriginRedirectBlocked:
        return str(CrossOriginRedirectBlocked())
    if type(error) is EffectResultUnavailable:
        return "The action was acknowledged, but its result was unavailable. Check the actual result before retrying."
    if type(error) is SQLiteResultValueError:
        return "The SQLite result contains a non-finite number. Return a finite number or explicit SQL NULL."
    if type(error) is FunctionResponseParseError:
        return (
            "The REST response could not be parsed. Check the endpoint response format."
        )
    if type(error) is SQLiteDeadlineExceeded:
        return "The SQLite query reached its deadline. Check for database contention or reduce the work performed by the query."
    if type(error) is SQLiteResultLimitExceeded:
        return "The SQLite result exceeded its configured limits. Reduce the rows or columns returned."
    if type(error) is AssistantPromptError:
        return str(error)
    if isinstance(error, TemplateError):
        return str(SanitizedTemplateError())
    if type(error) is SanitizedTemplateError:
        return str(SanitizedTemplateError())
    if type(error) is StorageRepairRequired:
        return "The store is quarantined. Have an administrator repair it or recover a validated backup into a clean assistant."
    if type(error) is EffectOutcomeUnknown:
        if error.lookup_failed is True:
            return str(EffectOutcomeUnknown(lookup_failed=True))
        return "An action may already have taken effect. Check the actual result before retrying."
    if type(error) is RepeatedRuleCommand:
        return str(RepeatedRuleCommand())
    if type(error) is EffectReplayBlocked:
        return "A previous effect is unacknowledged. Check the actual result before retrying."
    if (
        type(error) is SkillMetadataError
        and error.args
        and isinstance(error.args[0], str)
        and error.args[0]
        in {
            "Skill metadata is not a regular file",
            "Unable to read Skill metadata; check the file and its permissions",
            f"Skill metadata exceeds the {MAX_SKILL_METADATA_BYTES}-byte limit",
            "Skill metadata is not valid UTF-8",
            "SKILL.md is outside its Skill directory",
        }
    ):
        return str(error.args[0])
    return None


def sanitize_backend_error(error: BaseException) -> BaseException:
    from .action_timing import TimingClarificationRequired

    if isinstance(error, TimingClarificationRequired):
        return error
    if isinstance(error, (EffectResultUnavailable, SQLiteResultValueError)):
        return error
    if type(error) is FunctionValidationInfrastructureError:
        return FunctionValidationInfrastructureError(_INCOMPLETE_VALIDATION)
    if type(error) is RepeatRefusal and type(error.problem) is RepeatProblem:
        return RepeatRefusal(error.problem)
    if type(error) is RecorderReadError and type(error.problem) is RecorderProblem:
        return RecorderReadError(error.problem)
    if type(error) is AutomationValidationError:
        return AutomationValidationError()
    public = sanitize_template_error(error)
    if public is not error or isinstance(
        error,
        (
            SanitizedTemplateError,
            SanitizedBackendError,
            SanitizedUnexpectedBackendError,
            SanitizedRequestError,
            CrossOriginRedirectBlocked,
            InvalidIndirectTarget,
            InvalidScrapeSelector,
            EffectOutcomeUnknown,
        ),
    ):
        return public
    # These types control recovery and must retain their semantics through
    # nested/composite calls. Reconstruct them using fixed, source-free text.
    if type(error) is RepeatedRuleCommand:
        return RepeatedRuleCommand()
    if isinstance(error, EffectReplayBlocked):
        return EffectReplayBlocked(
            "A prior effect was not acknowledged, so this operation cannot safely repeat."
        )
    if isinstance(error, FunctionResponseParseError):
        return FunctionResponseParseError("REST response parsing failed")
    if isinstance(error, HomeAssistantError):
        return SanitizedBackendError()
    if isinstance(error, Exception):
        return SanitizedUnexpectedBackendError()
    return error


def sanitize_template_error(error: BaseException) -> BaseException:
    """Contain wrapped HA template errors without guessing credential formats."""
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (EffectOutcomeUnknown, EffectResultUnavailable)):
            return error
        if type(current) is AssistantPromptError:
            return current
        if isinstance(current, TemplateError):
            return SanitizedTemplateError()
        current = current.__cause__ or current.__context__
    return error
