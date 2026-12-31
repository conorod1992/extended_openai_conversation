"""Move optional context-summary maintenance off the completed-turn hot path."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from .agent_config import normalized_context_threshold
from .const import (
    CONF_CONTEXT_TRUNCATE_STRATEGY,
    CONTEXT_TRUNCATE_SUMMARIZE,
    LEGACY_CONTEXT_TRUNCATE_STRATEGY,
)
from .context import HistoryEstimator
from .context_summary import ContextSummaryResult, DeferredContextSummaryManager
from .debug import detached_debug_trace

if TYPE_CHECKING:
    from .prompt_cache import PerformanceOpenAIClientProxy
    from .usage import UsageManager

_DEFER_CONTEXT_SUMMARY: ContextVar[bool] = ContextVar(
    "extended_openai_defer_context_summary", default=False
)


@dataclass(frozen=True, slots=True)
class ContextSummaryProvider:
    """The parent route's transport, capabilities, moderation and accounting."""

    client: PerformanceOpenAIClientProxy
    provider: str
    capabilities: Mapping[str, Any]
    usage: UsageManager | None
    moderate_azure: bool
    conversation_tag: str | None = field(default=None, repr=False)


def _manager(entity: Any) -> DeferredContextSummaryManager:
    manager = getattr(entity, "_deferred_context_summary_manager", None)
    if manager is None:
        manager = DeferredContextSummaryManager()
        entity._deferred_context_summary_manager = manager
    return cast(DeferredContextSummaryManager, manager)


async def _summarize_detached(
    entity: Any,
    older: list[Any],
    model: str,
    api_mode: str,
    request_options: Mapping[str, Any] | None = None,
    provider_binding: ContextSummaryProvider | None = None,
) -> str | None:
    """Account background summary cost without mutating an already-finalized run."""
    usage = (
        provider_binding.usage
        if provider_binding is not None
        else getattr(entity, "_usage", None)
    )
    run_context = getattr(usage, "_current_run", None) if usage is not None else None
    token = run_context.set(None) if run_context is not None else None
    try:
        kwargs: dict[str, Any] = {}
        if request_options is not None:
            kwargs["request_options"] = request_options
        if provider_binding is not None:
            kwargs["provider_binding"] = provider_binding
        with detached_debug_trace():
            result = await entity._async_summarize_history(
                older, model, api_mode, **kwargs
            )
        return cast(str | None, result)
    finally:
        if run_context is not None and token is not None:
            run_context.reset(token)


async def async_apply_context_summary(entity: Any, chat_log: Any) -> bool:
    """Settle owned compaction before a provider round can prune its snapshot."""
    conversation_id = str(getattr(chat_log, "conversation_id", "") or "")
    if not conversation_id:
        return False
    return await _manager(entity).async_apply(
        conversation_id, chat_log.content, chat_log=chat_log
    )


@asynccontextmanager
async def context_summary_request(entity: Any, chat_log: Any) -> AsyncIterator[None]:
    """Apply a completed summary and scope deferral to one owned request."""
    await async_apply_context_summary(entity, chat_log)
    token = _DEFER_CONTEXT_SUMMARY.set(True)
    try:
        yield
    finally:
        _DEFER_CONTEXT_SUMMARY.reset(token)


async def schedule_context_summary(
    self: Any,
    chat_log: Any,
    *,
    observed_input_tokens: int | None = None,
    model: str | None = None,
    api_mode: str | None = None,
    estimate: HistoryEstimator | None = None,
    request_options: Mapping[str, Any] | None = None,
    provider_binding: ContextSummaryProvider | None = None,
) -> bool:
    """Schedule eligible optional maintenance, leaving direct truncation synchronous."""
    options = dict(
        request_options if request_options is not None else self.subentry.data
    )
    strategy = options.get(
        CONF_CONTEXT_TRUNCATE_STRATEGY, LEGACY_CONTEXT_TRUNCATE_STRATEGY
    )
    conversation_id = str(getattr(chat_log, "conversation_id", "") or "")
    if (
        _DEFER_CONTEXT_SUMMARY.get()
        and strategy == CONTEXT_TRUNCATE_SUMMARIZE
        and conversation_id
        and model is not None
        and api_mode is not None
    ):
        target_tokens = normalized_context_threshold(options)
        observed = observed_input_tokens or target_tokens + 1

        def schedule(
            coroutine: Any,
        ) -> asyncio.Future[ContextSummaryResult]:
            return cast(
                asyncio.Future[ContextSummaryResult],
                self.entry.async_create_background_task(
                    self.hass,
                    coroutine,
                    "EOAI deferred context summary",
                    eager_start=False,
                ),
            )

        if await _manager(self).async_schedule(
            conversation_id,
            chat_log.content,
            observed_input_tokens=observed,
            target_tokens=target_tokens,
            model=model,
            api_mode=api_mode,
            summarize=lambda older, summary_model, summary_api_mode: (
                _summarize_detached(
                    self,
                    older,
                    summary_model,
                    summary_api_mode,
                    options,
                    provider_binding,
                )
            ),
            scheduler=schedule,
            estimate=estimate,
        ):
            return True

    return False
