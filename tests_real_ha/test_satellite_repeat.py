"""Exercise local speech replay through real HA conversation and service paths."""

import pytest

from custom_components.extended_openai_conversation_responses import (
    intercom,
    satellite_repeat,
)
from homeassistant.components import conversation
from homeassistant.const import ATTR_SUPPORTED_FEATURES
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from tests_real_ha.test_cross_feature_acceptance import _action, _agent, _rule, _speech
from tests_real_ha.test_provider_wire_e2e import (
    _chat_sse_text,
    _chat_sse_tool_call,
    _install_wire,
)
from tests_real_ha.test_service_registry_acceptance import (
    _conversation_entity_id,
    _response_service_call,
)


def _satellite(hass, name):
    return (
        er.async_get(hass)
        .async_get_or_create("assist_satellite", "test", name)
        .entity_id
    )


async def _ask(hass, agent, satellite_id, text="Repeat that.", **kwargs):
    return await conversation.async_converse(
        hass=hass,
        text=text,
        conversation_id=kwargs.pop("conversation_id", None),
        language="en",
        agent_id=agent.entry.entry_id,
        satellite_id=satellite_id,
        **({"context": Context()} | kwargs),
    )


@pytest.mark.parametrize(
    "boundary", ["_async_process_with_continuity", "_async_process_claimed"]
)
async def test_reassigned_satellite_cannot_replay_replacement_answer(
    hass, monkeypatch, boundary
):
    agent = await _agent(hass)
    registry = er.async_get(hass)
    source = _satellite(hass, "kitchen")
    parked = "assist_satellite.parked"
    wire = _install_wire(monkeypatch, agent, [_chat_sse_text("Private reply.")])
    try:
        assert _speech(await _ask(hass, agent, source, "Hello")) == "Private reply."
        registry.async_update_entity(source, new_entity_id=parked)
        other = _satellite(hass, "bedroom")
        registry.async_update_entity(other, new_entity_id=source)
        original = getattr(agent, boundary)

        async def resume(*args, **kwargs):
            registry.async_update_entity(source, new_entity_id=other)
            registry.async_update_entity(parked, new_entity_id=source)
            return await original(*args, **kwargs)

        with monkeypatch.context() as patch:
            if boundary == "_async_process_with_continuity":
                patch.setattr(
                    agent, "_async_process_claimed",
                    lambda *a, **kw: pytest.fail("admitted a reassigned satellite"),
                )
            patch.setattr(agent, boundary, resume)
            result = await _ask(hass, agent, source)
            assert result.response.error_code is not None, _speech(result)
        assert _speech(await _ask(hass, agent, source)) == "Private reply."
        assert len(wire.requests) == 1
    finally:
        assert await hass.config_entries.async_unload(agent.entry.entry_id)


async def test_repeat_final_speech_and_expiry(hass, monkeypatch):
    agent = await _agent(
        hass,
        speech_processing_enabled=True,
        speech_regex_replacements=[{"pattern": "lamp", "replacement": "desk lamp"}],
    )
    source = _satellite(hass, "kitchen")
    other = _satellite(hass, "bedroom")
    now = 100.0
    monkeypatch.setattr(satellite_repeat, "monotonic", lambda: now)
    wire = _install_wire(
        monkeypatch, agent, [_chat_sse_text(s) for s in ("A lamp.", "B.", "Expired.")]
    )
    try:
        assert (
            _speech(await _ask(hass, agent, source, "What's that?")) == "A desk lamp."
        )
        assert _speech(await _ask(hass, agent, other)) == "B."
        assert _speech(await _ask(hass, agent, other, "Come again?")) == "B."
        now += 119
        for text in (
            "Repeat that.",
            "Say that again",
            "Can you repeat that?",
            "WHAT DID YOU JUST SAY?",
            "Please, repeat your last answer.",
        ):
            assert _speech(await _ask(hass, agent, source, text)) == "A desk lamp."
            assert agent._usage.runs[-1].request_count == 0
        assert len(wire.requests) == 2
        now += 1
        assert _speech(await _ask(hass, agent, source)) == "Expired."
        assert len(wire.requests) == 3
    finally:
        cache = agent._satellite_replies
        assert await hass.config_entries.async_unload(agent.entry.entry_id)
    assert not cache._answers
    assert agent._satellite_replies is None


async def test_only_unsigned_satellite_requests_use_cache(
    hass, monkeypatch, hass_admin_user
):
    agent = await _agent(hass)
    satellite = _satellite(hass, "study")
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_text(s)
            for s in (
                "Room.",
                "Text.",
                "Browser.",
                "Missing.",
                "Mismatch.",
                "Direct.",
                "Replacement.",
            )
        ],
    )
    try:
        assert _speech(await _ask(hass, agent, satellite, "Tell me a story")) == "Room."
        assert _speech(await _ask(hass, agent, None, device_id="desktop")) == "Text."
        signed = Context(user_id=hass_admin_user.id)
        assert _speech(await _ask(hass, agent, satellite, context=signed)) == "Browser."
        assert (
            _speech(await _ask(hass, agent, "assist_satellite.missing")) == "Missing."
        )
        assert (
            _speech(await _ask(hass, agent, satellite, device_id="unrelated"))
            == "Mismatch."
        )
        direct = await _response_service_call(
            hass,
            "process",
            {
                "agent_id": _conversation_entity_id(hass, agent.entry),
                "text": "repeat that",
                "satellite_id": satellite,
            },
        )
        assert direct["response"] == "Direct."
        assert not direct["handled_locally"] and "matched_intent" not in direct
        assert _speech(await _ask(hass, agent, satellite)) == "Room."
        er.async_get(hass).async_remove(satellite)
        assert (
            er.async_get(hass)
            .async_get_or_create(
                "assist_satellite",
                "test",
                "different-source",
                suggested_object_id=satellite.partition(".")[2],
            )
            .entity_id
            == satellite
        )
        assert _speech(await _ask(hass, agent, satellite)) == "Replacement."
        assert len(wire.requests) == 7
    finally:
        agent._satellite_replies.clear()


async def test_rule_wins_and_replay_never_reexecutes(hass, monkeypatch):
    agent = await _agent(hass)
    satellite = _satellite(hass, "hall")
    wire = _install_wire(monkeypatch, agent, [])
    calls = []

    async def turn_off(call):
        calls.append(call)

    hass.services.async_register("light", "turn_off", turn_off)
    hass.states.async_set("light.bedroom", "on")
    try:
        for phrase, answer in (("lights out", "Off."), ("repeat that", "Rule wins.")):
            await agent._request_rules.async_create(
                _rule(
                    "local_action",
                    {
                        "actions": [_action("light.bedroom")],
                        "success_response": answer,
                    },
                    phrase=phrase,
                )
            )
            assert _speech(await _ask(hass, agent, satellite, phrase)) == answer
            assert (
                _speech(await _ask(hass, agent, satellite, "Say that again!")) == answer
            )
        assert len(calls) == 2
        assert not wire.requests
    finally:
        agent._satellite_replies.clear()


async def test_repeat_stops_across_guest_boundaries(hass, monkeypatch):
    agent = await _agent(hass)
    source = _satellite(hass, "hall")
    wire = _install_wire(
        monkeypatch,
        agent,
        [_chat_sse_text(s) for s in ("Before.", "Guest.", "After.", "Fresh.")],
    )
    try:
        assert _speech(await _ask(hass, agent, source, "Hello")) == "Before."
        await agent._guest_mode.async_update_trusted(indefinite=True)
        assert _speech(await _ask(hass, agent, source)) == "Guest."
        await agent._guest_mode.async_disable_trusted()
        assert _speech(await _ask(hass, agent, source)) == "After."
        await agent._guest_mode.async_update_trusted(indefinite=True)
        await agent._guest_mode.async_disable_trusted()
        assert _speech(await _ask(hass, agent, source)) == "Fresh."
        assert len(wire.requests) == 4
    finally:
        agent._satellite_replies.clear()


@pytest.mark.parametrize("enabled", [False, True])
async def test_disabled_or_non_replay_requests_follow_normal_routing(
    hass, monkeypatch, enabled
):
    agent = await _agent(hass, repeat_last_response=enabled)
    source = _satellite(hass, "kitchen")
    texts = [
        "Hello",
        "Do that again",
        "Repeat the announcement",
        "Repeat that in French",
        "Repeat that more slowly",
        "Repeat the broadcast",
    ]
    if not enabled:
        texts.append("Repeat that")
    wire = _install_wire(monkeypatch, agent, [_chat_sse_text(s) for s in texts])
    try:
        for text in texts:
            assert _speech(await _ask(hass, agent, source, text)) == text
        assert len(wire.requests) == len(texts)
        assert bool(agent._satellite_replies._answers) is enabled
    finally:
        agent._satellite_replies.clear()


async def test_real_native_intent_response_is_also_repeatable(hass, monkeypatch):
    agent = await _agent(hass, local_intents_enabled=True)
    source = _satellite(hass, "lounge")
    wire = _install_wire(monkeypatch, agent, [])
    try:
        speech = _speech(await _ask(hass, agent, source, "what time is it"))
        assert speech and _speech(await _ask(hass, agent, source)) == speech
        assert not wire.requests
    finally:
        agent._satellite_replies.clear()


async def test_failed_rule_discards_previous_answer(hass, monkeypatch):
    agent = await _agent(hass)
    source = _satellite(hass, "hall")
    wire = _install_wire(
        monkeypatch, agent, [_chat_sse_text("Old."), _chat_sse_text("Fallback.")]
    )
    try:
        assert _speech(await _ask(hass, agent, source, "Hello")) == "Old."
        with monkeypatch.context() as patch:

            async def reject(*args, **kwargs):
                raise HomeAssistantError("denied")

            patch.setattr(
                "custom_components.extended_openai_conversation_responses.conversation.async_evaluate_rule",
                reject,
            )
            rejected = await _ask(hass, agent, source, "Run the rule")
            assert "denied" in rejected.response.speech["plain"]["speech"]
        assert _speech(await _ask(hass, agent, source)) == "Fallback."
        assert len(wire.requests) == 2
    finally:
        agent._satellite_replies.clear()


async def test_private_session_excludes_both_read_and_write(hass, monkeypatch):
    agent = await _agent(
        hass,
        archive_enabled=True,
        shared_archive_enabled=True,
        voice_scope_policy="shared",
    )
    source = _satellite(hass, "hall")
    wire = _install_wire(
        monkeypatch,
        agent,
        [_chat_sse_text(s) for s in ("Earlier.", "Private.", "New.")],
    )
    try:
        first = await _ask(hass, agent, source, "Hello")
        assert _speech(first) == "Earlier."
        session = next(iter(agent._archive._sessions.values()))
        await agent._archive.async_make_private(session.session_id)
        result = await _ask(hass, agent, source, conversation_id=first.conversation_id)
        assert _speech(result) == "Private."
        assert not agent._satellite_replies._answers
        assert _speech(await _ask(hass, agent, source)) == "New."
        assert len(wire.requests) == 3
    finally:
        agent._satellite_replies.clear()


async def test_reset_discards_previous_answer_and_reset_acknowledgement(
    hass, monkeypatch
):
    agent = await _agent(hass)
    source = _satellite(hass, "hall")
    wire = _install_wire(
        monkeypatch,
        agent,
        [
            _chat_sse_text("Old answer."),
            _chat_sse_tool_call("reset", "start_fresh_conversation", {}),
            _chat_sse_text("Starting fresh."),
            _chat_sse_text("New answer."),
        ],
    )
    try:
        first = await _ask(hass, agent, source, "Hello")
        assert _speech(first) == "Old answer."
        reset = await _ask(
            hass,
            agent,
            source,
            "Start a new conversation",
            conversation_id=first.conversation_id,
        )
        assert _speech(reset) == "Starting fresh."
        assert not agent._satellite_replies._answers
        assert _speech(await _ask(hass, agent, source)) == "New answer."
        assert len(wire.requests) == 4
    finally:
        agent._satellite_replies.clear()


async def test_delivery_is_not_a_conversation_turn_for_the_receiver(hass, monkeypatch):
    agent = await _agent(hass)
    kitchen, hall = (_satellite(hass, room) for room in ("kitchen", "hall"))
    for source in (kitchen, hall):
        hass.states.async_set(
            source, "idle", {ATTR_SUPPORTED_FEATURES: intercom.ANNOUNCE_FEATURE}
        )
    monkeypatch.setattr(intercom, "IDLE_STABILITY_SECONDS", 0)
    manager = await intercom.async_get_intercom(hass)
    await manager.async_set_enabled(True)
    announced = []

    async def announce(call):
        announced.append((call.data["entity_id"], call.data["message"]))

    hass.services.async_register("assist_satellite", "announce", announce)
    wire = _install_wire(monkeypatch, agent, [_chat_sse_text("Hall answer.")])
    try:
        assert _speech(await _ask(hass, agent, hall, "Hello")) == "Hall answer."
        sent = _speech(await _ask(hass, agent, kitchen, "Broadcast dinner is ready"))
        await hass.async_block_till_done()
        assert announced == [(hall, "dinner is ready")]
        assert _speech(await _ask(hass, agent, hall)) == "Hall answer."
        # The sender can repeat its own spoken acknowledgement, with no second delivery.
        assert _speech(await _ask(hass, agent, kitchen)) == sent
        await hass.async_block_till_done()
        assert len(wire.requests) == len(announced) == len(manager.history()) == 1
    finally:
        agent._satellite_replies.clear()
        await manager.async_shutdown()


async def test_admin_disable_then_reenable_does_not_restore_speech(
    hass, monkeypatch, hass_admin_user
):
    from custom_components.extended_openai_conversation_responses.management_ui import (
        async_management_command,
        persisted_config_projection,
    )

    agent = await _agent(hass)
    entry_id = agent.entry.entry_id
    source = _satellite(hass, "study")
    _install_wire(monkeypatch, agent, [_chat_sse_text("Initial.")])
    assert _speech(await _ask(hass, agent, source, "Hello")) == "Initial."
    original = agent._satellite_replies
    assert original._answers

    for enabled in (False, True):
        result = await async_management_command(
            hass,
            hass_admin_user.id,
            True,
            {
                "section": "configuration",
                "action": "save",
                "entry_id": entry_id,
                "subentry_id": agent.subentry.subentry_id,
                "revision": persisted_config_projection(agent.subentry).revision,
                "config": {"repeat_last_response": enabled},
            },
        )
        assert result["valid"]
        await hass.async_block_till_done()
        agent = conversation.async_get_agent(hass, entry_id)
        assert agent.subentry.data.get("repeat_last_response", True) is enabled
        assert not original._answers
        _install_wire(monkeypatch, agent, [_chat_sse_text("Fresh.")])
        assert _speech(await _ask(hass, agent, source)) == "Fresh."
        assert bool(agent._satellite_replies._answers) is enabled
    agent._satellite_replies.clear()


@pytest.mark.parametrize(
    ("language", "question", "answer", "followup", "second"),
    [
        (
            "fr",
            "Est-ce allumé ?",
            "Non, c’est éteint.",
            "Répète la commande.",
            "Aucune commande.",
        ),
        (
            "de",
            "Ist es warm?",
            "Nein, nur zwölf Grad.",
            "Wiederhole den Befehl.",
            "Kein Befehl.",
        ),
        (
            "ko",
            "켜져 있나요?",
            "아니요, 꺼져 있습니다.",
            "명령을 반복해 줘.",
            "명령이 없습니다.",
        ),
        (
            "pt-BR",
            "Está ligado?",
            "Não, está desligado.",
            "Repita o comando.",
            "Nenhum comando.",
        ),
    ],
)
async def test_localised_speech_does_not_add_replay_triggers(
    hass, monkeypatch, language, question, answer, followup, second
):
    """Keep translated prompts and replies separate from local intent matching."""
    instruction = f"{language} · {answer}"
    agent = await _agent(
        hass,
        prompt=instruction,
        repeat_last_response=True,
        speech_processing_enabled=True,
    )
    source = _satellite(hass, "kitchen")
    wire = _install_wire(
        monkeypatch, agent, [_chat_sse_text(answer), _chat_sse_text(second)]
    )

    async def turn(text):
        return await conversation.async_converse(
            hass=hass,
            text=text,
            conversation_id=None,
            language=language,
            agent_id=agent.entry.entry_id,
            satellite_id=source,
            context=Context(),
        )

    try:
        first = await turn(question)
        assert _speech(first) == answer
        assert first.response.language == language
        body = wire.requests[0]["body"]
        assert question in str(body) and instruction in str(body)
        # This existing phrase is local, regardless of UI language.
        assert _speech(await turn("Repeat that.")) == answer
        assert len(wire.requests) == 1
        # A request involving a command must still reach normal routing.
        assert _speech(await turn(followup)) == second
        assert len(wire.requests) == 2
        assert followup in str(wire.requests[1]["body"])
    finally:
        agent._satellite_replies.clear()
