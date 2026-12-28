"""Lose the HA process immediately after an acknowledged assistant access change."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import patch

from homeassistant import bootstrap, runner
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.components import conversation
from homeassistant.core import Context
from homeassistant.helpers import intent
from tests_real_ha import test_immediate_tool_process_crash as probe
from tests_real_ha.provider_wire_helpers import (
    _ScriptedWire,
    _chat_sse_text,
    _chat_sse_tool_call,
    _raw_client,
    _responses_sse_text,
    _responses_sse_tool_call,
)


async def verify_access(hass, agent, user, mode, restricted, calls):
    """Offer the same action from the provider, even when it was withheld."""
    call, text = (
        (_chat_sse_tool_call, _chat_sse_text)
        if mode == "chat_completions"
        else (_responses_sse_tool_call, _responses_sse_text)
    )
    status = "Just reading." if restricted else "Action accepted."
    wire = _ScriptedWire(
        [
            call("call_once", probe._TOOL_NAME, {"marker": "verify"}),
            text(status),
        ]
    )

    async def ask():
        return await conversation.async_converse(
            hass=hass,
            text="Check my setting",
            context=Context(user_id=user.id),
            conversation_id=None,
            language="en",
            agent_id=agent.entry.entry_id,
        )

    with patch.object(_raw_client(agent)._client, "send", wire.send):
        result = await ask()
        if restricted:
            # The non-advertised tool is rejected. A new text-only question
            # must still work without replaying that call.
            assert result.response.error_code == intent.IntentResponseErrorCode.UNKNOWN
            assert len(wire.requests) == 1
            assert not calls
            result = await ask()
    assert result.response.error_code is None
    assert result.response.as_dict()["speech"]["plain"]["speech"] == status
    assert len(wire.requests) == 2
    for request in wire.requests:
        body = request["body"]
        names = {
            t.get("function", t).get("name", t["type"]) for t in body.get("tools", [])
        }
        assert (probe._TOOL_NAME in names) is not restricted
        assert ("This assistant is read-only" in json.dumps(body)) is restricted
    assert calls == ([] if restricted else ["verify"])


async def run_phase(root: Path, phase: str, mode: str) -> None:
    probe._assert_source_component(root)
    from custom_components.extended_openai_conversation_responses.management_ui import (
        async_management_command,
    )

    hass = await bootstrap.async_setup_hass(
        runner.RuntimeConfig(config_dir=str(root), skip_pip=True)
    )
    assert hass is not None
    calls = []

    async def record(call):
        calls.append(call.data["marker"])

    hass.services.async_register(probe._SERVICE_DOMAIN, probe._SERVICE_NAME, record)
    await hass.async_start()
    try:
        assert phase in {"restrict", "allow", "confirm"}
        fresh = phase == "restrict"
        if not fresh:
            assert len(hass.config_entries.async_entries(probe.DOMAIN)) == 1
        entry = await probe._ensure_entry(hass)
        user = await hass.auth.async_create_user(
            "Local test " + phase, group_ids=[GROUP_ID_ADMIN]
        )
        agent = (
            await probe._configure_tool(hass, entry)
            if fresh
            else conversation.async_get_agent(hass, entry.entry_id)
        )

        async def manage(action, **kwargs):
            return await async_management_command(
                hass,
                user.id,
                True,
                {
                    "entry_id": entry.entry_id,
                    "subentry_id": agent.subentry.subentry_id,
                    "section": "configuration",
                    "action": action,
                    **kwargs,
                },
            )

        if not fresh:
            restricted = phase == "allow"
            current = (await manage("get"))["config"]
            assert current["api_mode"] == mode
            assert current["read_only"] is restricted
            assert agent.subentry.data["read_only"] is restricted
            assert (await probe._configured_tool(agent))["spec"][
                "name"
            ] == probe._TOOL_NAME
            await verify_access(hass, agent, user, mode, restricted, calls)
        if phase != "confirm":
            result = await manage(
                "save",
                revision=(await manage("get"))["revision"],
                config={
                    "read_only": fresh,
                    "api_mode": mode,
                    "chat_model": "gpt-5.6",
                    "reasoning_effort": "none",
                    "max_function_calls_per_conversation": 3,
                },
            )
            assert result["config"]["read_only"] is fresh
            # No intervening event loop turns or shutdown flush after success.
            os._exit(47)
    finally:
        await hass.async_stop(force=True)


async def unexpected_request(*args, **kwargs):
    raise AssertionError("Unexpected provider operation")


if __name__ == "__main__":
    # Let Core select its httpx alias before intercepting provider transport.
    import httpx

    with patch.object(httpx.AsyncClient, "send", unexpected_request):
        asyncio.run(
            run_phase(Path.cwd(), os.environ["ACCESS_PHASE"], os.environ["ACCESS_API"])
        )
