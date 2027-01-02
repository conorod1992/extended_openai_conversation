"""Exercise the 7.1 assistant defaults, upgrades, and output handling on HA."""

import asyncio
from copy import deepcopy
import json

import httpx
import pytest
import voluptuous as vol
import yaml

from custom_components.extended_openai_conversation_responses import backup, request
from custom_components.extended_openai_conversation_responses.action_timing import (
    model_timing_spec,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    agent_config_defaults,
)
from custom_components.extended_openai_conversation_responses.assistant_response import (
    OUTPUT_CUTOFF_NOTICE,
    OUTPUT_LIMIT_MESSAGE,
    completed_cutoff_prefix,
)
from custom_components.extended_openai_conversation_responses.built_in_functions import (
    can_upgrade_execute_services,
)
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION,
    DEFAULT_CONF_FUNCTION_TOOLS,
    DOMAIN,
    SERVICE_CALL_FUNCTION,
)
from custom_components.extended_openai_conversation_responses.management_ui import (
    async_management_command,
    persisted_config_projection,
)
from custom_components.extended_openai_conversation_responses.provider_errors import (
    provider_authentication_rejected,
)
from homeassistant.components import conversation
from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS
from homeassistant.exceptions import HomeAssistantError
from tests_real_ha.chat_sessions import async_get_chat_session
from tests_real_ha.test_assist_streaming_speech_processing import (
    _final_speech,
    _progressive_text,
    _record_assist_tts,
    _run_assist,
    _run_recorded_assist,
    _speech_agent,
)
from tests_real_ha.test_cross_feature_acceptance import _rule, _say, _speech
from tests_real_ha.test_provider_wire_e2e import (
    _agent,
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
    _prepare_service,
    _raw_client,
    _response_object,
    _response_text_item,
    _responses_sse_text,
)
from tests_real_ha.test_request_rules_script_semantics import _local
from tests_stress.test_os_storage_faults import real_store_io  # noqa: F401


def test_new_assistant_gets_maintained_timing_without_upgrading_legacy_defaults():
    legacy = yaml.safe_load(agent_config_defaults()["functions"])[0]
    fresh = yaml.safe_load(agent_config_defaults(new_assistant=True)["functions"])[0]
    assert legacy == DEFAULT_CONF_FUNCTION_TOOLS[0]
    assert can_upgrade_execute_services(legacy)
    assert fresh["action_timing"] is True
    assert fresh["spec"]["name"] == legacy["spec"]["name"]
    assert not can_upgrade_execute_services(fresh)
    spec = model_timing_spec(fresh["spec"])
    assert "timing" in spec["parameters"]["required"]
    assert spec["parameters"]["properties"]["timing"]["properties"]["mode"]["enum"] == [
        "now",
        "delay",
        "at",
    ]


async def _management(hass, agent, admin, section, action, **payload):
    return await async_management_command(
        hass,
        admin.id,
        True,
        {
            "section": section,
            "action": action,
            "entry_id": agent.entry.entry_id,
            "subentry_id": agent.subentry.subentry_id,
            **payload,
        },
    )


@pytest.mark.usefixtures("real_store_io")
async def test_upgrade_revision_failure_retry_and_references(hass, monkeypatch):
    from custom_components.extended_openai_conversation_responses import (
        restore_recovery,
    )

    legacy = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    legacy["spec"]["name"] = "run_services"
    legacy["enabled"] = False
    custom = deepcopy(legacy)
    custom["spec"]["name"] = "execute_services"
    custom["spec"]["parameters"]["properties"]["list"]["description"] = "Custom"
    group = {
        "id": "lights",
        "name": "Lights",
        "description": "Operate lights",
        "loading_mode": "on_demand",
        "functions": ["run_services"],
        "enabled": True,
    }
    agent = await _agent(
        hass,
        API_MODE_CHAT_COMPLETIONS,
        functions=[legacy, custom],
        function_groups=[group],
    )
    admin = await hass.auth.async_create_user(
        "Timing admin", group_ids=["system-admin"]
    )
    rule = await agent._request_rules.async_create(
        _local(
            [
                {
                    "action": f"{DOMAIN}.{SERVICE_CALL_FUNCTION}",
                    "data": {
                        "function": "run_services",
                        "arguments": {
                            "list": [
                                {
                                    "domain": "light",
                                    "service": "turn_off",
                                    "service_data": {"entity_id": "light.example"},
                                }
                            ]
                        },
                    },
                }
            ]
        )
    )
    revision = persisted_config_projection(agent.subentry).revision
    before = deepcopy(list(agent.subentry.data["functions"]))

    async def upgrade(name, expected=revision):
        return await _management(
            hass, agent, admin, "tools", "upgrade_timing", name=name, revision=expected
        )

    with pytest.raises(HomeAssistantError):
        await upgrade("run_services", "stale")
    with pytest.raises(HomeAssistantError, match="stock"):
        await upgrade("execute_services")
    persist = restore_recovery.async_persist_config_entries

    attempts = 0

    async def fail_once(*args):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("upgrade write failed")
        await persist(*args)

    monkeypatch.setattr(restore_recovery, "async_persist_config_entries", fail_once)
    with pytest.raises(OSError, match="upgrade write failed"):
        await upgrade("run_services")
    assert attempts == 2  # The rollback must also pass real on-disk verification.
    assert list(agent.subentry.data["functions"]) == before
    result = await upgrade(
        "run_services", persisted_config_projection(agent.subentry).revision
    )
    assert result["functions"] == [{**before[0], "action_timing": True}, before[1]]
    assert result["function_groups"] == [group]
    assert result["timing_upgrade_tools"] == []
    assert (
        agent._request_rules.function_references("run_services")[0]["id"] == rule["id"]
    )
    with pytest.raises(HomeAssistantError, match="stock"):
        await upgrade("run_services", result["revision"])


@pytest.mark.usefixtures("real_store_io")
async def test_verbosity_uses_effective_model_and_round_trips_settings(
    hass, monkeypatch
):
    agent = await _agent(
        hass, API_MODE_RESPONSES, max_function_calls_per_conversation=0
    )
    admin = await hass.auth.async_create_user(
        "Settings admin", group_ids=["system-admin"]
    )
    old = await backup.async_collect_backup_snapshot(hass, agent.entry, agent.subentry)
    old["agent"]["config"].pop("response_verbosity", None)
    saved = await _management(
        hass,
        agent,
        admin,
        "configuration",
        "save",
        revision=persisted_config_projection(agent.subentry).revision,
        config={"response_verbosity": "high"},
    )
    assert saved["valid"]
    # A settings save can schedule a Core reload. Take the backup only after
    # Core finishes handing the Request Rules store to the new assistant.
    await hass.async_block_till_done()
    agent = conversation.async_get_agent(hass, agent.entry.entry_id)
    snapshot = await backup.async_collect_backup_snapshot(
        hass, agent.entry, agent.subentry
    )
    assert snapshot["agent"]["config"]["response_verbosity"] == "high"
    for payload, expected in ((old, "default"), (snapshot, "high")):
        result = await backup.async_restore_backup(
            hass, agent.entry, agent.subentry, payload
        )
        assert result["status"] == "restored"
        assert agent.subentry.data.get("response_verbosity", "default") == expected

    await hass.async_block_till_done()
    agent = conversation.async_get_agent(hass, agent.entry.entry_id)
    await agent._request_rules.async_create(
        _rule(
            "model_routing",
            {"model": "gpt-4.1", "scope": "request", "reset": False},
            match_type="starts_with",
            phrase="use the other model",
        )
    )
    wire = _install_wire(monkeypatch, agent, [_responses_sse_text("Answer.")] * 2)
    assert _speech(await _say(hass, agent, "use the other model for this")) == "Answer."
    assert _speech(await _say(hass, agent, "Use your usual model")) == "Answer."
    routed, default = [item["body"] for item in wire.requests]
    assert routed["model"] == "gpt-4.1"
    assert "verbosity" not in routed.get("text", {})
    assert default["model"] == "gpt-5.6"
    assert default["text"]["verbosity"] == "high"


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_cutoff_keeps_only_completed_text_in_normal_continuation(
    hass,
    monkeypatch,
    mode,
    streaming,
):
    agent = await _agent(hass, mode, max_tokens=200)
    if not streaming:
        capabilities = request.request_model_capabilities
        # The second request uses the same mode and response adapter.
        monkeypatch.setattr(
            request,
            "request_model_capabilities",
            lambda *a, **kw: {
                **capabilities(*a, **kw),
                "streaming": False,
            },
        )

    def reply(text, *, cutoff=False):
        if mode == API_MODE_RESPONSES:
            item = _response_text_item(text)
            response = _response_object("resp-cutoff", [item])
            if cutoff:
                item["status"] = "incomplete"
                response.update(
                    status="incomplete",
                    incomplete_details={"reason": "max_output_tokens"},
                )
            if not streaming:
                return 200, response
            if not cutoff:
                return _responses_sse_text(text)
            terminal = {
                "type": "response.incomplete",
                "response": response,
                "sequence_number": 2,
            }
            initial = _responses_sse_text(text).decode().split("\n\n")[:2]
            return (
                "\n\n".join([*initial, f"data: {json.dumps(terminal)}", "", ""])
            ).encode()

        if not streaming:
            return 200, {
                "id": "chatcmpl-cutoff",
                "object": "chat.completion",
                "created": 0,
                "model": "gpt-5.6",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "length" if cutoff else "stop",
                        "message": {"role": "assistant", "content": text},
                    }
                ],
            }
        result = _chat_sse_text(text)
        return (
            result.replace(b'"finish_reason": "stop"', b'"finish_reason": "length"')
            if cutoff
            else result
        )

    first_sentence = "Start with a clean filter."
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            reply(first_sentence + " Next fit the", cutoff=True),
            reply("Fit the new filter into the bracket."),
        ],
    )
    result = await _say(hass, agent, "How do I change the filter?")
    assert _speech(result) == f"{first_sentence}\n\n{OUTPUT_CUTOFF_NOTICE}"
    assert not result.continue_conversation
    assert len(wire.requests) == 1
    assert agent._usage.requests[-1].error_type == "TokenLengthExceededError"
    followup = await _say(hass, agent, "continue", result.conversation_id)
    assert _speech(followup) == "Fit the new filter into the bracket."
    assert len(wire.requests) == 2
    body = wire.requests[-1]["body"]
    assert first_sentence in json.dumps(body)
    assert "Next fit the" not in json.dumps(body)
    key = "max_output_tokens" if mode == API_MODE_RESPONSES else "max_completion_tokens"
    assert (
        wire.requests[0]["body"][key] == body[key] == agent.subentry.data["max_tokens"]
    )


async def test_assist_cutoff_notice_does_not_repeat_streamed_answer(
    hass,
    hass_ws_client,
    monkeypatch,
):
    agent = await _speech_agent(hass, **{CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION: 0})
    answer = "Start with a clean filter."
    cutoff = _chat_sse_text(answer).replace(
        b'"finish_reason": "stop"', b'"finish_reason": "length"'
    )
    wire = _install_wire(monkeypatch, agent, [cutoff])
    events = await _run_assist(
        await hass_ws_client(hass),
        pipeline_id=agent.entity_id,
        conversation_id="output-cutoff",
    )
    progress = _progressive_text(events)
    assert progress.count(answer) == 1
    assert progress.count(OUTPUT_CUTOFF_NOTICE) == 1
    assert progress.split() == f"{answer} {OUTPUT_CUTOFF_NOTICE}".split()
    assert _final_speech(events).count(answer) == 1
    assert len(wire.requests) == 1


async def test_assist_waits_for_chat_completions_answer_with_tools_enabled(
    hass,
    hass_ws_client,
    monkeypatch,
):
    agent = await _speech_agent(hass)
    answer = "Start with a clean filter."
    opening = json.loads(_chat_sse_text(answer + " ").splitlines()[0][6:])
    terminal = deepcopy(opening)
    opening["choices"][0]["finish_reason"] = None
    terminal["choices"][0]["delta"] = {}
    terminal_sent = False
    speech_after_terminal = []
    requests = []

    class SplitReply(httpx.AsyncByteStream):
        async def __aiter__(self):
            nonlocal terminal_sent
            yield f"data: {json.dumps(opening)}\n\n".encode()
            terminal_sent = True
            yield f"data: {json.dumps(terminal)}\n\ndata: [DONE]\n\n".encode()

    async def send(request, **_kwargs):
        body = json.loads(request.content)
        assert any(
            tool["function"]["name"] == "execute_services" for tool in body["tools"]
        )
        requests.append(body)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=SplitReply(),
            request=request,
        )

    handle = agent._async_handle_chat_log

    async def observe(chat_log, *args, **kwargs):
        listener = chat_log.delta_listener
        assert listener is not None

        def observe_delta(log, delta):
            if delta.get("content"):
                speech_after_terminal.append(terminal_sent)
            listener(log, delta)

        chat_log.delta_listener = observe_delta
        try:
            return await handle(chat_log, *args, **kwargs)
        finally:
            chat_log.delta_listener = listener

    monkeypatch.setattr(agent, "_async_handle_chat_log", observe)
    monkeypatch.setattr(_raw_client(agent)._client, "send", send)
    events = await _run_assist(
        await hass_ws_client(hass),
        pipeline_id=agent.entity_id,
        conversation_id="tool-capable-chat-answer",
    )
    assert speech_after_terminal and all(speech_after_terminal)
    assert _progressive_text(events).strip() == _final_speech(events) == answer
    assert len(requests) == 1


@pytest.mark.parametrize("cutoff", [False, True], ids=["completed", "cutoff"])
async def test_assist_streams_confirmed_final_answer_with_tools_before_terminal(
    hass,
    hass_ws_client,
    monkeypatch,
    cutoff,
):
    agent = await _speech_agent(hass, api_mode=API_MODE_RESPONSES)
    answer = "Start with a clean filter."
    frames = [
        json.loads(line.removeprefix("data: "))
        for line in _responses_sse_text(answer + " ").decode().splitlines()
        if line.startswith("data: ")
    ]
    frames[0]["item"]["phase"] = "final_answer"
    frames[2]["item"]["phase"] = "final_answer"
    terminal = frames[-1]
    terminal["response"]["output"][0]["phase"] = "final_answer"
    if cutoff:
        terminal["type"] = "response.incomplete"
        terminal["sequence_number"] = 2
        terminal["response"].update(
            status="incomplete",
            incomplete_details={"reason": "max_output_tokens"},
        )
        terminal["response"]["output"][0]["status"] = "incomplete"

    speech_received = asyncio.Event()
    terminal_sent = asyncio.Event()
    requests = []

    class GatedReply(httpx.AsyncByteStream):
        async def __aiter__(self):
            for frame in frames[:2]:
                yield f"data: {json.dumps(frame)}\n\n".encode()
            await speech_received.wait()
            if not cutoff:
                yield f"data: {json.dumps(frames[2])}\n\n".encode()
            terminal_sent.set()
            yield f"data: {json.dumps(terminal)}\n\n".encode()

    async def send(request, **_kwargs):
        body = json.loads(request.content)
        assert any(tool["name"] == "execute_services" for tool in body["tools"])
        requests.append(body)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=GatedReply(),
            request=request,
        )

    def observe(event):
        delta = (event.get("data") or {}).get("chat_log_delta") or {}
        assert "_eoc_final_answer" not in delta
        if not speech_received.is_set() and (text := _progressive_text([event])):
            assert "Start" in text
            assert not terminal_sent.is_set()
            speech_received.set()

    monkeypatch.setattr(_raw_client(agent)._client, "send", send)
    events = await _run_assist(
        await hass_ws_client(hass),
        pipeline_id=agent.entity_id,
        conversation_id="tool-capable-final-answer",
        on_event=observe,
    )
    assert speech_received.is_set() and terminal_sent.is_set()
    progress = _progressive_text(events)
    assert progress.count("Start with") == 1
    if cutoff:
        assert progress.count(OUTPUT_CUTOFF_NOTICE) == 1
        assert (
            _final_speech(events).split() == f"{answer} {OUTPUT_CUTOFF_NOTICE}".split()
        )
    else:
        assert progress.strip() == _final_speech(events) == answer
    assert len(requests) == 1


@pytest.mark.parametrize(
    "change",
    [
        "opening-commentary", "late-commentary", "terminal-commentary",
        "done-commentary", "terminal-role", "terminal-unknown-phase",
        "terminal-identity", "terminal-text", "deferred-call", "replaced-reasoning",
    ],
)
async def test_cutoff_reconciles_every_stage_before_speaking_or_saving(
    hass, hass_ws_client, monkeypatch, change,
):
    agent = await _speech_agent(hass, api_mode=API_MODE_RESPONSES)
    tts = await _record_assist_tts(hass, monkeypatch)
    calls = await _prepare_service(hass)
    claim = "I switched off the provider wire test light. All the lights are now off. "
    opening, delta, done, end = [
        json.loads(line[6:]) for line in _responses_sse_text(claim).splitlines()
        if line.startswith(b"data: {")
    ]
    done["item"]["status"] = "incomplete"
    end["type"] = "response.incomplete"
    end["response"].update(
        status="incomplete", incomplete_details={"reason": "max_output_tokens"},
    )
    final = end["response"]["output"][0]
    final["status"] = "incomplete"
    stream = [opening, delta, done, end]
    if change == "opening-commentary":
        opening["item"]["phase"] = "commentary"
    elif change == "late-commentary":
        done["item"]["phase"] = final["phase"] = "commentary"
    elif change == "terminal-commentary":
        final["phase"] = "commentary"
        stream.remove(done)
    elif change == "done-commentary":
        done["item"]["phase"] = "commentary"
    elif change == "terminal-role":
        final["role"] = "user"
    elif change == "terminal-unknown-phase":
        final["phase"] = "progress"
    elif change == "terminal-identity":
        final["id"] = "different-item"
    elif change == "terminal-text":
        final["content"][0]["text"] = "Unrelated answer."
    elif change == "replaced-reasoning":
        opening["item"] = {"type":"reasoning", "id":"reasoning", "summary":[]}
        stream = [opening, end]
    elif change == "deferred-call":
        # Index 1 is buffered while the first item is unfinished.
        stream[2] = {
            "type": "response.output_item.added", "output_index": 1, "sequence_number": 2,
            "item": {
                "id": "call", "type": "function_call", "status": "in_progress",
                "name": "execute_services", "arguments": "", "call_id": "call-test",
            },
        }
    body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in stream).encode()
    wire = _install_wire(monkeypatch, agent, [body, _responses_sse_text("A follow-up.")])
    client = await hass_ws_client(hass)
    events = await _run_recorded_assist(
        hass,
        client,
        pipeline_id=agent.entity_id,
        conversation_id="unsafe-cutoff",
        text="Turn off the provider wire test light",
    )
    assert any(tool["name"] == "execute_services" for tool in wire.requests[0]["body"]["tools"])
    assert _final_speech(events) == OUTPUT_LIMIT_MESSAGE
    assert OUTPUT_LIMIT_MESSAGE in "".join(tts)
    saved = [item.content for log in hass.data[DATA_CHAT_LOGS].values()
             for item in log.content if getattr(item, "role", "") == "assistant"]
    await _run_assist(
        client, pipeline_id=agent.entity_id, conversation_id="unsafe-cutoff",
        text="What about the bedroom?",
    )
    assert not calls
    assert len(wire.requests) == 2
    output = str((tts, _progressive_text(events), saved, wire.requests[1]["body"]))
    assert "switched off" not in output
    assert "Unrelated answer" not in output


@pytest.mark.parametrize(
    "snapshot", ["longer", "empty", "no-tools", "next-item", "midword", "raw-midword"]
)
async def test_cutoff_delivers_only_the_remaining_answer(
    hass, hass_ws_client, monkeypatch, snapshot,
):
    agent = await _speech_agent(
        hass, api_mode=API_MODE_RESPONSES,
        speech_processing_enabled=snapshot != "raw-midword",
        **({CONF_MAX_FUNCTION_CALLS_PER_CONVERSATION: 0} if snapshot == "no-tools" else {}),
    )
    tts = await _record_assist_tts(hass, monkeypatch)
    first, second = "Start with a clean filter.", "Then check the vent."
    opening, delta, done, end = [
        json.loads(line[6:]) for line in _responses_sse_text(first + " ").splitlines()
        if line.startswith(b"data: {")
    ]
    end["type"] = "response.incomplete"
    end["response"].update(
        status="incomplete", incomplete_details={"reason": "max_output_tokens"},
    )
    final = end["response"]["output"][0]
    final["status"] = "incomplete"
    if snapshot != "no-tools":
        opening["item"]["phase"] = done["item"]["phase"] = final["phase"] = "final_answer"
    frames = [opening, delta]
    if snapshot in ("empty", "no-tools"):
        end["response"]["output"] = []
    elif snapshot.endswith("midword"):
        delta["delta"] = "Start with a clean fil"
    elif snapshot == "longer":
        final["content"][0]["text"] += second + " Also try"
    else:
        frames.append(done)
        other = _response_text_item(second + " Also try")
        other.update(id="suffix", status="incomplete")
        end["response"]["output"] = [done["item"], other]
        frames += [
            {**opening, "output_index":1, "item":{**other, "content":[], "status":"in_progress"}},
            {**delta, "output_index":1, "item_id":"suffix", "delta":second + " Also try"},
        ]
    frames.append(end)
    body = "".join(
        f"data: {json.dumps(dict(frame, sequence_number=i))}\n\n"
        for i, frame in enumerate(frames)
    ).encode()
    wire = _install_wire(monkeypatch, agent, [body])
    events = await _run_recorded_assist(
        hass,
        await hass_ws_client(hass),
        pipeline_id=agent.entity_id,
        conversation_id="cutoff-remainder",
    )
    expected = [first, *([second] if snapshot in ("longer", "next-item") else []), OUTPUT_CUTOFF_NOTICE]
    for output in (_progressive_text(events), _final_speech(events), "".join(tts)):
        assert output.split() == " ".join(expected).split()
    assert len(wire.requests) == 1


@pytest.mark.parametrize("complete_sentence", [True, False], ids=["usable", "empty"])
async def test_assist_responses_cutoff_discards_unmarked_preamble_before_final(
    hass,
    hass_ws_client,
    monkeypatch,
    complete_sentence,
):
    agent = await _speech_agent(hass, api_mode=API_MODE_RESPONSES)
    preamble = "I can look into that."
    sentence = "Start with a clean filter."
    final_text = f"{sentence} Then check the" if complete_sentence else "Start with a"

    def frames(text):
        return [
            json.loads(line.removeprefix("data: "))
            for line in _responses_sse_text(text).decode().splitlines()
            if line.startswith("data: ")
        ]

    preliminary = frames(preamble)[:3]
    opening, delta, _, terminal = frames(final_text)
    opening["item"].update(id="msg-final", phase="final_answer")
    delta["item_id"] = "msg-final"
    for index, frame in enumerate((opening, delta), start=3):
        frame.update(output_index=1, sequence_number=index)
    terminal.update(type="response.incomplete", sequence_number=5)
    response = terminal["response"]
    response["output"][0].update(
        id="msg-final", phase="final_answer", status="incomplete"
    )
    response["output"].insert(0, preliminary[-1]["item"])
    response.update(
        status="incomplete",
        incomplete_details={"reason": "max_output_tokens"},
    )
    body = "".join(
        f"data: {json.dumps(frame)}\n\n"
        for frame in [*preliminary, opening, delta, terminal]
    ).encode()
    wire = _install_wire(
        monkeypatch, agent, [body, _responses_sse_text("A follow-up.")]
    )
    client = await hass_ws_client(hass)
    events = await _run_assist(
        client,
        pipeline_id=agent.entity_id,
        conversation_id="cutoff-after-preamble",
    )
    assert preamble not in _progressive_text(events)
    expected = (
        f"{sentence} {OUTPUT_CUTOFF_NOTICE}"
        if complete_sentence
        else OUTPUT_LIMIT_MESSAGE
    )
    assert _final_speech(events).split() == expected.split()
    assert len(wire.requests) == 1
    assert any(
        tool["name"] == "execute_services" for tool in wire.requests[0]["body"]["tools"]
    )

    intent_end = next(event for event in events if event["type"] == "intent-end")
    conversation_id = intent_end["data"]["intent_output"]["conversation_id"]
    followup = await _run_assist(
        client,
        pipeline_id=agent.entity_id,
        conversation_id=conversation_id,
        text="What can I do next?",
    )
    assert _final_speech(followup) == "A follow-up."
    history = json.dumps(wire.requests[1]["body"]["input"])
    assert preamble not in history
    assert (sentence in history) is complete_sentence


@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
@pytest.mark.parametrize(
    "kind,partial",
    [
        (kind, partial)
        for kind in ("single", "batch", "multiple")
        for partial in (False, True)
    ]
    + [("mixed", False), ("uncertain", False)],
)
async def test_cutoff_preserves_service_receipts(
    hass, monkeypatch, mode, kind, partial
):
    from homeassistant.components.homeassistant.exposed_entities import (
        async_expose_entity,
    )
    from tests_real_ha.provider_wire_helpers import _responses_sse_tool_call
    from tests_real_ha.test_provider_wire_e2e import register_entity_service_probe

    tool = deepcopy(DEFAULT_CONF_FUNCTION_TOOLS[0])
    if kind == "single":
        tool["function"]["name"] = "execute_service_single"
        tool["spec"]["parameters"] = {"type": "object"}
    agent = await _agent(
        hass, mode, functions=[tool], function_tool_error_recovery=True
    )
    calls = []

    async def turn_off(call):
        calls.append(call.data["entity_id"])
        if kind == "uncertain" or (kind == "mixed" and len(calls) == 2):
            raise HomeAssistantError("Device did not acknowledge")
        hass.states.async_set(call.data["entity_id"][0], "off")

    register_entity_service_probe(hass, "light", "turn_off", turn_off)
    rows = []
    for index in range(2 if kind in {"multiple", "mixed"} else 1):
        target = f"light.cutoff_{index}"
        hass.states.async_set(target, "on")
        async_expose_entity(hass, "conversation", target, True)
        rows.append(
            {
                "domain": "light",
                "service": "turn_off",
                "service_data": {"entity_id": [target]},
            }
        )
    args = rows[0] if kind == "single" else {"list": rows}
    text = "Everything worked. More det" if partial else "Unfinished"
    if mode == API_MODE_RESPONSES:
        call = _responses_sse_tool_call(tool_arguments=args)
        item = _response_text_item(text)
        item["status"] = "incomplete"
        response = _response_object("resp-limit", [item])
        response.update(
            status="incomplete", incomplete_details={"reason": "max_output_tokens"}
        )
        event = {
            "type": "response.incomplete",
            "response": response,
            "sequence_number": 2,
        }
        initial = _responses_sse_text(text).decode().split("\n\n")[:2]
        cutoff = "\n\n".join([*initial, f"data: {json.dumps(event)}", "", ""]).encode()
    else:
        call = _chat_sse_tool_call(arguments=args)
        cutoff = _chat_sse_text(text).replace(
            b'"finish_reason": "stop"', b'"finish_reason": "length"'
        )
    wire = _install_wire(monkeypatch, agent, [call, cutoff])
    result = await _say(hass, agent, "Turn the lights off")
    assert len(calls) == len(rows)
    if kind in {"mixed", "uncertain"}:
        # A handler that raises stops the turn before a provider continuation.
        assert len(wire.requests) == 1
        speech = _speech(result, successful=False)
        assert ("accepted" in speech) == (kind == "mixed")
        assert "Check" in speech, speech
        return
    assert len(wire.requests) == 2
    assert all(
        hass.states.get(f"light.cutoff_{i}").state == "off" for i in range(len(rows))
    )
    speech = _speech(result)
    assert OUTPUT_LIMIT_MESSAGE in speech
    assert "Check the result before repeating the request." in speech
    assert "Everything worked" not in speech
    assert not result.continue_conversation
    if kind == "multiple":
        assert "accepted 2 commands" in speech
    else:
        assert "accepted the command" in speech

    if kind == "batch" and partial:
        # A fresh provider call ID must not re-authorize the same command.
        retry = call.replace(b"call-provider-wire", b"call-retry-wire")
        wire = _install_wire(monkeypatch, agent, [retry])
        await _say(hass, agent, "Continue", result.conversation_id)
        assert len(calls) == 1
        history = json.dumps(wire.requests[0]["body"])
        assert "Check the result before repeating" in history
        assert "Everything worked" not in history


async def test_assist_cutoff_streams_receipt_once(hass, hass_ws_client, monkeypatch):
    agent = await _speech_agent(hass)
    calls = await _prepare_service(hass)
    cutoff = _chat_sse_text("Everything worked. More det").replace(
        b'"finish_reason": "stop"', b'"finish_reason": "length"'
    )
    _install_wire(monkeypatch, agent, [_chat_sse_tool_call(), cutoff])
    events = await _run_assist(
        await hass_ws_client(hass),
        pipeline_id=agent.entity_id,
        conversation_id="service-cutoff",
    )
    assert len(calls) == 1
    for speech in (_progressive_text(events), _final_speech(events)):
        assert speech.count("Home Assistant accepted the command.") == 1
        assert speech.count("Check the result before repeating the request.") == 1
        assert speech.count(OUTPUT_LIMIT_MESSAGE) == 1
        assert "Everything worked" not in speech


async def test_cutoff_of_conditional_finalizer_drops_draft_and_never_replays_action(
    hass,
    monkeypatch,
):
    agent = await _agent(
        hass, API_MODE_CHAT_COMPLETIONS, continue_conversation="conditional"
    )
    calls = await _prepare_service(hass)
    finalizer = _chat_sse_tool_call(
        call_id="incomplete-finalizer",
        name="set_continue_conversation",
        raw_arguments='{"response":"I turned',
    ).replace(b'"finish_reason": "tool_calls"', b'"finish_reason": "length"')
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_tool_call(),
            _chat_sse_text("Provisional answer."),
            finalizer,
        ],
    )
    result = await _say(hass, agent, "Turn off the provider wire test light")
    assert _speech(result) == (
        "Home Assistant accepted the command. Check the result before repeating the request. "
        + OUTPUT_LIMIT_MESSAGE
    )
    assert not result.continue_conversation
    assert len(calls) == 1
    assert len(wire.requests) == 3


@pytest.mark.parametrize(
    ("model", "mode", "provider", "value", "expected"),
    [
        ("gpt-5.6", API_MODE_RESPONSES, {}, "high", "high"),
        ("gpt-6.1-terra", API_MODE_RESPONSES, {}, "low", "low"),
        ("gpt-5.6", API_MODE_RESPONSES, {}, "default", None),
        ("gpt-5.6", API_MODE_CHAT_COMPLETIONS, {}, "low", None),
        (
            "gpt-5.6",
            API_MODE_RESPONSES,
            {"base_url": "https://gateway.invalid/v1"},
            "high",
            None,
        ),
        ("gpt-4.1", API_MODE_RESPONSES, {}, "medium", None),
    ],
)
def test_verbosity_wire_requires_known_direct_responses(
    model, mode, provider, value, expected
):
    snapshot = request.build_provider_request_snapshot(
        {"chat_model": model, "api_mode": mode, "response_verbosity": value},
        provider,
    )
    assert snapshot.api_kwargs.get("text", {}).get("verbosity") == expected


async def test_responses_verbosity_merges_with_structured_format(hass, monkeypatch):
    agent = await _agent(hass, API_MODE_RESPONSES, response_verbosity="low")
    wire = _install_wire(
        monkeypatch, agent, [_responses_sse_text('{"ready":true}')] * 2
    )
    for purpose in ("conversation", "ai_task"):
        with async_get_chat_session(hass) as session:
            with conversation.async_get_chat_log(hass, session) as chat_log:
                chat_log.async_add_user_content(
                    conversation.UserContent(content="Ready?")
                )
                await agent._async_handle_chat_log(
                    chat_log,
                    function_tools=[],
                    exposed_entities=[],
                    structure=vol.Schema({vol.Required("ready"): bool}),
                    structure_schema={
                        "type": "object",
                        "properties": {"ready": {"type": "boolean"}},
                        "required": ["ready"],
                        "additionalProperties": False,
                    },
                    request_purpose=purpose,
                )
    text, task_text = [item["body"]["text"] for item in wire.requests]
    assert text["verbosity"] == "low"
    assert text["format"]["schema"]["required"] == ["ready"]
    assert task_text == {"format": text["format"]}


async def test_responses_cutoff_discards_provisional_text_and_incomplete_call(
    hass, monkeypatch
):
    agent = await _agent(hass, API_MODE_RESPONSES)
    calls = await _prepare_service(hass)
    capabilities = request.request_model_capabilities
    monkeypatch.setattr(
        request,
        "request_model_capabilities",
        lambda *a, **kw: {
            **capabilities(*a, **kw),
            "streaming": False,
        },
    )
    provisional = _response_text_item("The light is off.")
    provisional["phase"] = "commentary"
    response = _response_object(
        "resp-cutoff-tool",
        [
            {
                "id": "reasoning-cutoff",
                "type": "reasoning",
                "summary": [
                    {"type": "summary_text", "text": "Hidden reasoning."},
                ],
            },
            provisional,
            {
                "id": "fc-cutoff",
                "type": "function_call",
                "name": "execute_services",
                "status": "incomplete",
                "call_id": "cutoff-call",
                "arguments": '{"list": [',
            },
        ],
    )
    response.update(
        status="incomplete", incomplete_details={"reason": "max_output_tokens"}
    )
    wire = _install_wire(monkeypatch, agent, [(200, response)])
    result = await _say(hass, agent, "Turn off the provider wire test light")
    assert _speech(result) == OUTPUT_LIMIT_MESSAGE
    assert not calls
    assert len(wire.requests) == 1


async def test_responses_cutoff_with_only_whitespace_gets_plain_limit(
    hass,
    monkeypatch,
):
    agent = await _agent(hass, API_MODE_RESPONSES)
    frames = [
        json.loads(line.removeprefix("data: "))
        for line in _responses_sse_text("   ").decode().splitlines()
        if line.startswith("data: ")
    ]
    terminal = frames[-1]
    terminal["type"] = "response.incomplete"
    terminal["response"].update(
        status="incomplete",
        incomplete_details={"reason": "max_output_tokens"},
    )
    body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames).encode()
    wire = _install_wire(monkeypatch, agent, [body])
    assert _speech(await _say(hass, agent, "What should I do?")) == OUTPUT_LIMIT_MESSAGE
    assert len(wire.requests) == 1


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("烤箱已关闭。计时器还", "烤箱已关闭。"),
        ("「終了！」タイマーは", "「終了！」"),
        ("もう一度？それ", "もう一度？"),
        ("She said “all clear.” Then she", "She said “all clear.”"),
        ('He replied ("yes!"). And', 'He replied ("yes!").'),
        ('She whispered "Ready!" Be', 'She whispered "Ready!"'),
        ("Operating normally (for now.) Then", "Operating normally (for now.)"),
        ("1. Check the tim", ""),
        ("Ready.\n  12. Check the tim", "Ready."),
        ("Ready.\n2.\nCheck the tim", "Ready."),
        ("1. Check the timer. 2", "1. Check the timer."),
        ("The price is 3.14 per", ""),
        ("Ready.\n```py\nprint(42)  # 例。\n", "Ready."),
    ],
)
def test_cutoff_sentence_boundaries(text, expected):
    assert completed_cutoff_prefix(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("オーブンはオフです。タイマーは", "オーブンはオフです。"),
        ("She said “all clear.” Then she", "She said “all clear.”"),
        ("1. Check the tim", ""),
    ],
)
@pytest.mark.parametrize("mode", [API_MODE_CHAT_COMPLETIONS, API_MODE_RESPONSES])
async def test_cutoff_notice_requires_a_useful_answer(
    hass, monkeypatch, mode, text, expected
):
    agent = await _agent(hass, mode)
    if mode == API_MODE_RESPONSES:
        item = _response_text_item(text)
        item["status"] = "incomplete"
        response = _response_object("resp-limit", [item])
        response.update(
            status="incomplete", incomplete_details={"reason": "max_output_tokens"}
        )
        terminal = {"type": "response.incomplete", "response": response, "sequence_number": 2}
        data = f"data: {json.dumps(terminal)}\n\n".encode()
    else:
        data = _chat_sse_text(text).replace(
            b'"finish_reason": "stop"', b'"finish_reason": "length"'
        )
    wire = _install_wire(monkeypatch, agent, [data])
    result = await _say(hass, agent, "What should I do?")
    assert _speech(result) == (
        f"{expected}\n\n{OUTPUT_CUTOFF_NOTICE}" if expected else OUTPUT_LIMIT_MESSAGE
    )
    assert len(wire.requests) == 1


@pytest.mark.parametrize(
    ("status", "code"),
    [
        ("failed", None),
        ("completed", None),
        ("incomplete", "invalid_api_key"),
        ("incomplete", "insufficient_quota"),
    ],
)
async def test_conflicting_cutoff_does_not_confirm_or_repeat_an_action(
    hass, monkeypatch, hass_ws_client, status, code
):
    agent = await _speech_agent(hass, api_mode=API_MODE_RESPONSES)
    calls = await _prepare_service(hass)
    spoken = await _record_assist_tts(hass, monkeypatch)
    frames = [
        json.loads(line.removeprefix("data: "))
        for line in _responses_sse_text("I switched off the test light. I will").decode().splitlines()
        if line.startswith("data: ")
    ]
    frames[-2]["item"]["status"] = "incomplete"
    terminal = frames[-1]
    terminal["type"] = "response.incomplete"
    response = terminal["response"]
    response.update(
        status=status,
        incomplete_details={"reason": "max_output_tokens"},
        error={"code": code, "message": "synthetic"} if code else None,
    )
    response["output"][0]["status"] = "incomplete"
    body = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames).encode()
    wire = _install_wire(monkeypatch, agent, [body])
    await _run_recorded_assist(
        hass,
        await hass_ws_client(hass),
        pipeline_id=agent.entity_id,
        text="Turn off the provider wire test light",
        conversation_id="conflicting-cutoff",
    )
    assert not calls
    assert len(wire.requests) == 1
    assert not agent._usage.runs[-1].successful
    assert "switched off" not in "".join(spoken)
    assert OUTPUT_LIMIT_MESSAGE not in "".join(spoken)
    assert provider_authentication_rejected(hass, agent.entry) == (code == "invalid_api_key")
