"""Opt-in live comparison using the archived EOAI agent and real HA tool loop."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
import inspect
import json
from pathlib import Path
import re
from statistics import median
import sys
from time import monotonic
from traceback import extract_tb
from unittest.mock import patch

from tests_real_ha.test_live_openai_full_e2e import (
    DOMAIN,
    JourneyFailure,
    ProviderTrace,
    _conversation_subentry,
    _require,
)

START_SHA = "919c3f2ca8d81f43b9d4706f773101d3014ed28c"
MODEL = "gpt-6.2-sol"
EFFORT = "low"
TIER = "default"
REPETITIONS = 3
TURN_REQUEST_LIMIT = 3
TURN_TIMEOUT = 17
LOADER = "load_function_groups"
SEARCH_ITEMS = {"tool_search_call", "tool_search_output"}
DRIVING = "next_driving_lesson"
MUSIC = "next_music_lesson"
THEORY = "next_theory_class"
STATUS = "fixture_station_status"
DENIED = "private_lesson_register"
GROUPS = {
    "driving": ("Practical driving lessons behind the wheel.", [DRIVING, DENIED]),
    "music": ("Instrument lessons and rehearsals.", [MUSIC]),
    "theory": ("Classroom driving theory courses and exams.", [THEORY]),
}
FIXTURES = {
    DRIVING: (
        "Find the next practical, behind-the-wheel driving lesson.",
        "Thursday at 14:25",
        "Rowan",
    ),
    MUSIC: ("Find the next music or instrument lesson.", "Saturday at 11:15", "Morgan"),
    THEORY: (
        "Find the next classroom driving theory class.",
        "Friday at 09:40",
        "Sage",
    ),
    STATUS: ("Read the current benchmark station status.", "amber", "Jules"),
    DENIED: ("Read the restricted lesson register.", "denied-fixture-token", "Cameron"),
}
ALLOWED = frozenset(FIXTURES) - {DENIED}
TOKEN_FIELDS = ("input", "cached", "cache_write", "output", "reasoning")
TIME_ANSWERS = {
    "specialist": r"(?<!\d)(?:14:25|2:25\s*p\.?m\.?)(?!\d)",
    "competing": r"(?<!\d)0?9:40(?:\s*a\.?m\.?)?(?!\d)",
}


def entity_id(name):
    return f"sensor.benchmark_{name}"


def arguments(name):
    return {"entity_ids": [entity_id(name)]}


def tool_definition(name):
    description, _, _ = FIXTURES[name]
    return {
        "spec": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": {
                    "entity_ids": {
                        "description": "Use the fixture entity ID for this lookup.",
                        "type": "array",
                        "items": {"type": "string", "enum": [entity_id(name)]},
                    }
                },
                "required": ["entity_ids"],
                "additionalProperties": False,
            },
        },
        "function": {"type": "native", "name": "get_history"},
        "enabled": True,
    }


@dataclass(frozen=True)
class Case:
    question: str
    expected_tool: str | None
    answer: str


CASES = {
    "specialist": Case("When is my next driving lesson?", DRIVING, "14:25"),
    "follow_up": Case(
        "Refresh the lookup for that lesson. Who is teaching it?", DRIVING, "rowan"
    ),
    "ordinary": Case("What is the benchmark station status?", STATUS, "amber"),
    "plain": Case("How many sides does a hexagon have? Reply with a digit.", None, "6"),
    "competing": Case(
        "When is my next classroom driving theory class? I mean the classroom session, "
        "not the driving lesson behind the wheel.",
        THEORY,
        "09:40",
    ),
}


def wire_tools(tools):
    """Enumerate leaf functions inside the request's tool catalogue."""
    for tool in tools:
        if tool["type"] == "namespace":
            yield from tool["tools"]
        elif tool["type"] == "function":
            yield tool


def output_id(item):
    return item.get("id") or item.get("call_id")


def usage_counts(input_tokens, cached, cache_write, output_tokens, reasoning):
    values = (input_tokens, cached, cache_write, output_tokens, reasoning)
    _require(
        all(type(value) is int and value >= 0 for value in values)
        and cached + cache_write <= input_tokens
        and reasoning <= output_tokens,
        "Invalid terminal usage counters",
    )
    return dict(zip(TOKEN_FIELDS, values, strict=True))


def estimate(tokens):
    # Standard Sol prices per million, including the 30-minute explicit-cache write.
    return round(
        (
            (tokens["input"] - tokens["cached"] - tokens["cache_write"]) * 2
            + tokens["cached"] * 0.10
            + tokens["cache_write"] * 2.50
            + tokens["output"] * 10
        )
        / 1_000_000,
        9,
    )


class BenchmarkTrace(ProviderTrace):
    """Observe genuine EOAI turns and adapt the test arm at the SDK boundary."""

    def __init__(self, agent, arm, saved_items, schemas):
        super().__init__(agent)
        self.arm = arm
        self.saved_items = saved_items
        self.schemas = schemas
        self.outputs = []
        self.usage = []
        self.reported_usage = []
        self.first_call = None
        self.first_speech = None
        self.response_status = []
        self.first_tools = []
        self.outbound_tools = []
        self.replayed_discovery = []
        self.discovery = []
        self.safe_failure = None
        self.failure_frames = []
        self.last_event = None
        self._original_create = self._sdk.responses.create
        self._original_transform = agent._transform_responses_stream
        self._original_usage = agent._usage.async_record_request

    async def create(self, *args, **kwargs):
        if self.arm == "B":
            # Use exactly the function definitions admitted by EOAI for arm C.
            # The provider sees only namespace descriptions before discovery.
            grouped = {name for _, names in GROUPS.values() for name in names}
            tools = kwargs["tools"]
            tools_by_name = {tool["name"]: tool for tool in wire_tools(tools)}
            native_tools = [tool for tool in tools if tool.get("name") not in grouped]
            for group_id, (description, names) in GROUPS.items():
                deferred = [
                    {**tools_by_name[name], "defer_loading": True}
                    for name in names
                    if name in tools_by_name
                ]
                if deferred:
                    native_tools.append(
                        {
                            "type": "namespace",
                            "name": group_id,
                            "description": description,
                            "tools": deferred,
                        }
                    )
            kwargs["tools"] = [*native_tools, {"type": "tool_search"}]
            # The current stateless adapter retains ordinary output items. Restore
            # hosted discovery before its original next item, without executing it.
            history = []
            for item in kwargs["input"]:
                if saved := self.saved_items.get(output_id(item)):
                    discovery, original_item = saved
                    history.extend(discovery)
                    # Preserve the SDK-native function call with its namespace.
                    item = original_item if item["type"] == "function_call" else item
                history.append(item)
            kwargs["input"] = history
        kwargs["parallel_tool_calls"] = False
        return await self._original_create(*args, **kwargs)

    async def send(self, request, *args, **kwargs):
        from custom_components.extended_openai_conversation_responses.request import (
            START_FRESH_CONVERSATION_TOOL_NAME,
        )

        _require(
            len(self.requests) < TURN_REQUEST_LIMIT, "Provider request budget exceeded"
        )
        _require(request.url.path == "/v1/responses", "Unexpected provider endpoint")
        body = json.loads(request.content)
        _require(
            body.get("model") == MODEL
            and body.get("stream") is True
            and body.get("store") is False
            and body.get("reasoning", {}).get("effort") == EFFORT
            and body.get("service_tier") == TIER,
            "Unexpected model, effort, processing tier or Responses mode",
        )
        functions = list(wire_tools(body["tools"]))
        advertised = [tool["name"] for tool in functions]
        _require(
            set(advertised) <= ALLOWED | {LOADER, START_FRESH_CONVERSATION_TOOL_NAME}
            and len(set(advertised)) == len(advertised),
            "Rejected an unexpected or duplicate function before sending",
        )
        for tool in functions:
            name = tool["name"]
            if name in ALLOWED:
                schema = {
                    key: value for key, value in tool.items() if key != "defer_loading"
                }
                _require(
                    self.schemas.setdefault(name, schema) == schema,
                    "Tool schema changed",
                )
        if self.arm == "B":
            _require(
                any(tool.get("type") == "tool_search" for tool in body["tools"])
                and {tool["name"] for tool in functions if tool.get("defer_loading")}
                == ALLOWED - {STATUS},
                "Hosted tool catalogue was changed by the SDK",
            )
        if not self.requests:
            self.first_tools = advertised
        self.outbound_tools.append(advertised)
        self.replayed_discovery.append(
            sum(item.get("type") in SEARCH_ITEMS for item in body["input"])
        )
        self.requests.append(body)
        try:
            response = await self._original_send(request, *args, **kwargs)
        except Exception:
            self.response_status.append(None)
            raise
        self.response_status.append(response.status_code)
        return response

    async def observe(self, stream, request_number):
        discovery_indexes = set()
        async for event in stream:
            if event.type.startswith("response.tool_search"):
                self.last_event = "tool_search stream event"
                if self.arm == "B":
                    continue
            elif event.type in {
                "response.output_item.added",
                "response.output_item.done",
            }:
                kind = event.item.type
                self.last_event = [
                    event.type,
                    kind
                    if kind in SEARCH_ITEMS | {"reasoning", "function_call", "message"}
                    else "other",
                ]
                if self.arm == "B" and kind in SEARCH_ITEMS:
                    discovery_indexes.add(event.output_index)
                    continue
            if event.type == "response.output_item.done":
                item = event.item
                if (
                    item.type == "function_call"
                    and item.name != LOADER
                    and self.first_call is None
                ):
                    self.first_call = self.elapsed()
            if event.type == "response.completed":
                response = event.response
                _require(
                    request_number == len(self.outputs) + 1,
                    "Missing or duplicate terminal response",
                )
                _require(
                    response.service_tier == TIER, "Unexpected effective service tier"
                )
                raw = response.usage.model_dump(exclude_unset=True)
                usage = usage_counts(
                    raw["input_tokens"],
                    raw["input_tokens_details"]["cached_tokens"],
                    raw["input_tokens_details"].get("cache_write_tokens", 0),
                    raw["output_tokens"],
                    raw["output_tokens_details"]["reasoning_tokens"],
                )
                self.usage.append(usage)
                output = [
                    item.model_dump(exclude_unset=True, by_alias=True)
                    for item in response.output
                ]
                self.outputs.append(output)
                pending = []
                found = []
                for item in output:
                    if item["type"] in SEARCH_ITEMS:
                        _require(
                            item.get("execution") == "server",
                            "Discovery was not server-executed",
                        )
                        if item["type"] == "tool_search_output":
                            discovered = {
                                tool["name"] for tool in wire_tools(item["tools"])
                            }
                            _require(
                                discovered <= ALLOWED - {STATUS},
                                "Hosted discovery returned an unadmitted function",
                            )
                        pending.append(item)
                        found.append(item["type"])
                    else:
                        identity = output_id(item)
                        if identity and (pending or item.get("namespace")):
                            self.saved_items[identity] = (pending, item)
                            pending = []
                _require(
                    not pending,
                    "Search had no following response item to anchor replay",
                )
                self.discovery.append(found)
                if self.arm == "B" and discovery_indexes:
                    _require(
                        discovery_indexes
                        == {
                            index
                            for index, item in enumerate(output)
                            if item["type"] in SEARCH_ITEMS
                        },
                        "Hosted stream and terminal discovery items disagree",
                    )
                    # The stock EOAI stream parser settles function and message
                    # slots. Project the hosted-only slots out of that view and
                    # retain their original items separately for stateless replay.
                    event = event.model_copy(
                        update={
                            "response": response.model_copy(
                                update={
                                    "output": [
                                        item
                                        for index, item in enumerate(response.output)
                                        if index not in discovery_indexes
                                    ],
                                }
                            ),
                        }
                    )
            if (
                self.arm == "B"
                and (index := getattr(event, "output_index", None)) is not None
            ):
                if index in discovery_indexes:
                    continue
                shift = sum(discovery < index for discovery in discovery_indexes)
                if shift:
                    event = event.model_copy(update={"output_index": index - shift})
            yield event

    def transform(self, chat_log, stream, *args, **kwargs):
        return self._original_transform(
            chat_log, self.observe(stream, len(self.requests)), *args, **kwargs
        )

    async def record_usage(self, *args, **kwargs):
        usage = kwargs["usage"]
        self.reported_usage.append(
            (
                usage.input_tokens,
                usage.cached_input_tokens,
                usage.output_tokens,
                usage.reasoning_tokens,
            )
        )
        return await self._original_usage(*args, **kwargs)

    def elapsed(self):
        return round((monotonic() - self.started) * 1000)

    async def handle(self, chat_log, *args, **kwargs):
        original_listener = chat_log.delta_listener

        def speech_listener(log, delta):
            if delta.get("content") and self.first_speech is None:
                self.first_speech = self.elapsed()
            if original_listener is not None:
                original_listener(log, delta)

        chat_log.delta_listener = speech_listener
        try:
            return await super().handle(chat_log, *args, **kwargs)
        except JourneyFailure as error:
            self.safe_failure = str(error)
            raise
        except Exception as error:
            self.failure_frames = [
                f"{Path(frame.filename).name}:{frame.name}:{frame.lineno}"
                for frame in extract_tb(error.__traceback__)[-10:]
            ]
            raise
        finally:
            chat_log.delta_listener = original_listener

    @contextmanager
    def installed(self):
        with (
            super().installed(),
            patch.object(self._sdk.responses, "create", self.create),
            patch.object(self.agent, "_transform_responses_stream", self.transform),
            patch.object(self.agent._usage, "async_record_request", self.record_usage),
        ):
            yield

    def prove(self, case_name, speech):
        case = CASES[case_name]
        _require(not self.tool_failed, "Local dispatch failed")
        _require(
            len(self.usage) == len(self.requests), "Missing terminal provider usage"
        )
        _require(
            self.reported_usage
            == [
                (row["input"], row["cached"], row["output"], row["reasoning"])
                for row in self.usage
            ],
            "EOAI Usage differed from provider usage",
        )
        expected = case.expected_tool
        expected_load = self.arm == "A" and case_name in {"specialist", "competing"}
        expected_search = self.arm == "B" and case_name in {"specialist", "competing"}
        expected_names = ([LOADER] if expected_load else []) + (
            [expected] if expected else []
        )
        calls = [
            (number, item)
            for number, output in enumerate(self.outputs, start=1)
            for item in output
            if item["type"] == "function_call"
        ]
        _require(
            [item["name"] for _, item in calls] == expected_names,
            "Wrong, missing or unnecessary provider function call",
        )
        _require(
            [item.name for item in self.dispatches] == ([expected] if expected else []),
            "Wrong, missing or unnecessary local dispatch",
        )
        _require(
            len(self.requests) == 1 + len(expected_names), "Unexpected EOAI round trips"
        )
        discoveries = [kind for round_items in self.discovery for kind in round_items]
        _require(
            (
                discoveries == ["tool_search_call", "tool_search_output"]
                if expected_search
                else not discoveries
            ),
            "Wrong, missing or unnecessary hosted discovery",
        )
        if expected_load:
            _, call = calls[0]
            group = "driving" if expected == DRIVING else "theory"
            _require(
                json.loads(call["arguments"]) == {"groups": [group]}, "Wrong EOAI group"
            )
        if expected_search:
            _require(
                self.discovery[0] == discoveries and self.replayed_discovery[1] == 2,
                "Hosted discovery was not in the original call round and replayed",
            )
        if expected:
            number, call = calls[-1]
            dispatch = self.dispatches[0]
            _require(
                dispatch.request_number == number
                and self.first_call is not None
                and call["call_id"] == dispatch.call_id
                and json.loads(call["arguments"])
                == dispatch.arguments
                == arguments(expected)
                and expected in self.outbound_tools[number - 1],
                "Function dispatch did not match the advertised provider call",
            )
            matching = [
                item
                for item in self.requests[number]["input"]
                if item.get("call_id") == dispatch.call_id
            ]
            _require(
                [item["type"] for item in matching]
                == ["function_call", "function_call_output"]
                and FIXTURES[expected][1].lower() in matching[1]["output"].lower(),
                "Continuation lacked the fixture result",
            )
            correct = (
                re.search(TIME_ANSWERS[case_name], speech.lower()) is not None
                if case_name in TIME_ANSWERS
                else case.answer in speech.lower()
            )
            _require(correct, "Wrong final answer")
        else:
            _require(speech.strip().rstrip(".") == case.answer, "Wrong final answer")
        _require(
            not any(
                value.lower() in speech.lower()
                for name, (_, value, _) in FIXTURES.items()
                if name != expected
            ),
            "Final answer contained the wrong fixture value",
        )

    def measurements(self):
        totals = {key: sum(row[key] for row in self.usage) for key in TOKEN_FIELDS}
        complete = bool(self.requests) and len(self.usage) == len(self.requests)
        return {
            "ms_to_function_call": self.first_call,
            "ms_to_speech_delta": self.first_speech,
            "provider_requests": len(self.requests),
            "http_statuses": self.response_status,
            "initial_functions": self.first_tools,
            "dispatches": [
                item.name if item.name in ALLOWED else "<unexpected>"
                for item in self.dispatches
            ],
            "last_stream_item": self.last_event,
            "failure_frames": self.failure_frames,
            "function_calls": [
                {
                    "request": number,
                    "name": item["name"]
                    if item["name"] in ALLOWED | {LOADER}
                    else "<unexpected>",
                }
                for number, output in enumerate(self.outputs, start=1)
                for item in output
                if item["type"] == "function_call"
            ],
            "hosted_discovery": self.discovery,
            "replayed_discovery_items": self.replayed_discovery,
            "round_usage": self.usage,
            "token_totals": totals if complete else None,
            "estimated_usd": estimate(totals) if complete else None,
        }


async def configure(hass, entry, arm):
    from custom_components.extended_openai_conversation_responses import (
        agent_config,
        const,
    )
    from homeassistant.components import conversation

    subentry = _conversation_subentry(entry)
    groups = [
        {
            "id": group_id,
            "name": group_id.title(),
            "description": description,
            "functions": members,
            "enabled": True,
            "loading_mode": "on_demand" if arm == "A" else "always",
        }
        for group_id, (description, members) in GROUPS.items()
    ]
    references = "\n".join(
        f"Record {number:04}: synthetic benchmark reference reserved for prompt cache measurement."
        for number in range(110)
    )
    updates = {
        const.CONF_API_MODE: const.API_MODE_RESPONSES,
        const.CONF_CHAT_MODEL: MODEL,
        const.CONF_REASONING_EFFORT: EFFORT,
        const.CONF_SERVICE_TIER: TIER,
        const.CONF_MAX_TOKENS: 512,
        const.CONF_CONTINUE_CONVERSATION: const.CONTINUE_CONVERSATION_DEFAULT,
        const.CONF_FUNCTION_TOOLS: [tool_definition(name) for name in FIXTURES],
        const.CONF_FUNCTION_GROUPS: groups,
        const.CONF_EXPOSED_ENTITIES_ENABLED: True,
        const.CONF_CURRENT_DATETIME_ENABLED: False,
        const.CONF_KNOWLEDGE_ENABLED: False,
        const.CONF_ARCHIVE_ENABLED: False,
        const.CONF_MEMORY_MODE: const.MEMORY_MODE_OFF,
        const.CONF_TEMPORARY_MEMORY: const.TEMPORARY_MEMORY_OFF,
        const.CONF_WEB_SEARCH: False,
        const.CONF_GUEST_MODE_ENABLED: False,
        const.CONF_GUEST_POLICY_VERSION: const.GUEST_POLICY_VERSION,
        const.CONF_GUEST_FUNCTION_POLICY: "custom",
        const.CONF_GUEST_ALLOWED_FUNCTION_NAMES: sorted(ALLOWED),
        const.CONF_GUEST_ALLOWED_GROUP_IDS: [],
        const.CONF_PROMPT: (
            "You are a Home Assistant assistant for a fictional test venue. "
            "For fixture lookups, use the relevant available tool and answer from its result. "
            "When asked to refresh a fixture, fetch it again. Keep answers concise. "
            "Ignore the reference records below.\n"
            f"{references}"
        ),
    }
    merged = agent_config.merge_agent_config(dict(subentry.data), updates)
    hass.config_entries.async_update_subentry(entry, subentry, data=merged)
    await hass.async_block_till_done()
    _require(
        await hass.config_entries.async_reload(entry.entry_id), "Agent reload failed"
    )
    await hass.async_block_till_done()
    agent = conversation.async_get_agent(hass, entry.entry_id)
    _require(
        agent is not None, "Home Assistant did not register the conversation agent"
    )
    if not agent._guest_mode.is_active():
        await agent._guest_mode.async_restrict(start_now=True, make_indefinite=True)
    return agent


def seed(hass):
    from homeassistant.components.homeassistant.exposed_entities import (
        async_expose_entity,
    )
    from homeassistant.helpers import entity_registry

    for name in FIXTURES:
        if name == DENIED:
            continue
        fixture = entity_registry.async_get(hass).async_get_or_create(
            "sensor",
            "hosted_tool_search_benchmark",
            name,
            suggested_object_id=f"benchmark_{name}",
        )
        _require(fixture.entity_id == entity_id(name), "Unexpected fixture entity ID")
        hass.states.async_set(
            fixture.entity_id, "ready", {"friendly_name": f"Fixture {name}"}
        )
        async_expose_entity(hass, "conversation", fixture.entity_id, True)


async def fixture_history(native, hass, config, args, context, exposed_entities):
    """Replace only the Recorder data source of the live Native Function Tool."""
    from custom_components.extended_openai_conversation_responses.native_read_scope import (
        current_native_read_entities,
    )

    (fixture_id,) = args["entity_ids"]
    native.validate_entity_ids(
        hass,
        [fixture_id],
        current_native_read_entities(hass, exposed_entities),
        require_available=False,
    )
    name = fixture_id.removeprefix("sensor.benchmark_")
    _require(
        name in ALLOWED and args == arguments(name), "Unexpected fixture backend input"
    )
    _, value, instructor = FIXTURES[name]
    return {"value": value, "instructor": instructor}


async def prove_denied(agent):
    from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
        tool_result_data,
    )
    from custom_components.extended_openai_conversation_responses.model_tool_results import (
        local_function_results,
    )
    from homeassistant.helpers import llm

    # Exercise the real latest-config execution gate with a forged call to the
    # configured forbidden tool, separately from measured live turns.
    policy = agent._effective_guest_policy()
    _require(
        policy.guest_active
        and all(policy.allows_configured_tool(name) for name in ALLOWED)
        and not policy.allows_configured_tool(DENIED),
        "Guest Mode did not resolve the expected fixture allowlist",
    )
    forbidden = next(
        tool
        for tool in agent._get_configured_function_tools()
        if tool["spec"]["name"] == DENIED
    )
    with local_function_results():
        result = await agent._execute_function_tool(
            forbidden,
            llm.ToolInput(
                id="benchmark-denied",
                tool_name=DENIED,
                tool_args=arguments(DENIED),
                external=True,
            ),
            None,
            [],
        )
    denial = tool_result_data(result)["result"]
    _require(
        denial.get("status") == "denied" and denial.get("reason") == "guest_mode",
        "Forbidden tool was not denied",
    )


async def turn(hass, trace, case_name, previous_id, sample):
    from homeassistant.components import conversation
    from homeassistant.core import Context

    case = CASES[case_name]
    trace.started = monotonic()
    try:
        with trace.installed():
            result = await asyncio.wait_for(
                conversation.async_converse(
                    hass=hass,
                    text=case.question,
                    conversation_id=previous_id,
                    context=Context(),
                    language="en",
                    agent_id=trace.agent.entry.entry_id,
                ),
                timeout=TURN_TIMEOUT,
            )
    except Exception as error:
        duration = trace.elapsed()
        failure = (
            str(error) if isinstance(error, JourneyFailure) else type(error).__name__
        )
        conversation_id = None
    else:
        duration = trace.elapsed()
        conversation_id = result.conversation_id
        try:
            _require(
                result.response.error_code is None,
                "Home Assistant returned a conversation error",
            )
            if previous_id is not None:
                _require(
                    conversation_id == previous_id, "Follow-up changed conversation"
                )
            speech = (
                result.response.as_dict()
                .get("speech", {})
                .get("plain", {})
                .get("speech")
            )
            _require(isinstance(speech, str) and speech.strip(), "Missing final answer")
            trace.prove(case_name, speech)
        except JourneyFailure as error:
            failure = str(error)
        else:
            failure = None
    return conversation_id, {
        "arm": trace.arm,
        "case": case_name,
        "sample": sample,
        "turn_ms": duration,
        "failure": failure,
        "provider_issue": trace.provider_issue,
        "failure_type": trace.failure_type,
        "trace_failure": trace.safe_failure,
        **trace.measurements(),
    }


async def run_benchmark(hass, entry, config_dir, report):
    from custom_components.extended_openai_conversation_responses.functions.native import (
        NativeFunction,
    )

    report.update(
        {
            "schema": "eoai-hosted-tool-search-v1",
            "starting_sha": START_SHA,
            "reasoning_effort": EFFORT,
            "service_tier": TIER,
            "maximum": {"turns": 45, "requests": 135},
            "samples": [],
            "guest_execution_gate": [],
        }
    )
    seed(hass)
    schemas = {}
    with patch.object(NativeFunction, "get_history", fixture_history):
        for sample in range(REPETITIONS):
            # Cross over configuration order. The specialist and its follow-up
            # share an HA conversation, and each other case starts a new one.
            arms = "BCA"[sample:] + "BCA"[:sample]
            for arm in arms:
                agent = await configure(hass, entry, arm)
                _require(
                    Path(inspect.getfile(type(agent)))
                    .resolve()
                    .is_relative_to(config_dir / "custom_components" / DOMAIN),
                    "Home Assistant did not load the archived candidate component",
                )
                await prove_denied(agent)
                report["guest_execution_gate"].append(
                    {"arm": arm, "sample": sample + 1}
                )
                order = ("specialist", "ordinary", "plain", "competing")
                order = order[sample:] + order[:sample]
                for case_name in order:
                    saved_items = {}
                    trace = BenchmarkTrace(agent, arm, saved_items, schemas)
                    conversation_id, row = await turn(
                        hass, trace, case_name, None, sample + 1
                    )
                    report["samples"].append(row)
                    if (
                        sample == 0
                        and arm == "B"
                        and case_name == "specialist"
                        and (row["failure_frames"] and not row["round_usage"])
                    ):
                        report["detail"] = (
                            "Hosted route failed before terminal usage in the first turn"
                        )
                        return
                    if case_name == "specialist":
                        if not conversation_id or row["failure"]:
                            report["samples"].append(
                                {
                                    "arm": arm,
                                    "case": "follow_up",
                                    "sample": sample + 1,
                                    "failure": "Prerequisite specialist turn failed",
                                    "provider_requests": 0,
                                }
                            )
                            continue
                        continuation = BenchmarkTrace(agent, arm, saved_items, schemas)
                        _, row = await turn(
                            hass, continuation, "follow_up", conversation_id, sample + 1
                        )
                        report["samples"].append(row)
    report["status"] = (
        "failed" if any(row["failure"] for row in report["samples"]) else "success"
    )


def span(values):
    values = [value for value in values if value is not None]
    return f"{median(values):g} [{min(values):g}, {max(values):g}]" if values else "—"


def print_summary(report):
    print("### Hosted tool search through EOAI")
    print()
    print(f"Checkout `{report['checkout_sha']}` · start `{START_SHA}`")
    print(
        f"HA {report['homeassistant_version']} · OpenAI SDK {report['openai_sdk_version']} · {MODEL} / {EFFORT} / {TIER}"
    )
    print()
    if detail := report.get("detail"):
        print(f"Setup failure — {detail}\n")
    print(
        "A = EOAI loader, B = hosted search, C = upfront. Median [min, max] for correct turns."
    )
    print()
    print(
        "| Case | Arm | Correct/attempted | Turn ms | First function ms | Chat-log speech ms | Requests | Input | Cached read | Cache write | Output | Reasoning | Est. USD |"
    )
    print("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for case_name in CASES:
        for arm in "ABC":
            rows = [
                row
                for row in report.get("samples", [])
                if row["case"] == case_name and row["arm"] == arm
            ]
            valid = [row for row in rows if not row["failure"]]
            metrics = [
                span([row[key] for row in valid])
                for key in (
                    "turn_ms",
                    "ms_to_function_call",
                    "ms_to_speech_delta",
                    "provider_requests",
                )
            ]
            metrics.extend(
                span([row["token_totals"][key] for row in valid])
                for key in TOKEN_FIELDS
            )
            metrics.append(span([row["estimated_usd"] for row in valid]))
            print(
                "| "
                + " | ".join([case_name, arm, f"{len(valid)}/{len(rows)}", *metrics])
                + " |"
            )
    print()
    print(
        "Reported cached reads establish cache warmth independently of the HA conversation. "
        "Reasoning tokens are already part of billed output. Chat-log speech time is measured inside HA."
    )
    print()
    for arm in "ABC":
        rows = [row for row in report.get("samples", []) if row["arm"] == arm]
        readiness = Counter(
            "cached" if row["round_usage"][0]["cached"] else "uncached"
            for row in rows
            if row.get("round_usage")
        )
        failures = Counter(row["failure"] for row in rows if row["failure"])
        print(
            f"- {arm} initial-request cache observations {dict(readiness)}. Failures {dict(failures)}."
        )


if __name__ == "__main__":
    print_summary(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8")))
