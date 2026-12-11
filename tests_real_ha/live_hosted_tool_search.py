"""Bounded synthetic hosted search experiment through genuine HA and EOAI."""

from contextlib import contextmanager, suppress
from hashlib import sha256
from importlib.metadata import version
import inspect
import json
import os
from statistics import median
from time import monotonic
from traceback import extract_tb
from uuid import uuid4

import httpx

from tests_real_ha.test_live_openai_full_e2e import (
    ProviderTrace,
    _conversation_subentry,
    _require,
)

MODEL = "gpt-6.2-sol"
BASE_SHA = "6c688469399550492c0d09742b9d2c324bee9087"
BLOCKS = ("ABC", "BCA", "CAB")
DENIED = "private_lesson_lookup"
DRIVING = "next_driving_lesson"
ALWAYS = "fixture_office_hours"
GROUPS = {
    "driving": (
        "Driving tuition and road-test appointments",
        DRIVING,
        "next_road_test",
    ),
    "music": (
        "Piano and guitar tuition appointments",
        "next_piano_lesson",
        "next_guitar_lesson",
    ),
    "sports": (
        "Swimming and tennis coaching appointments",
        "next_swim_lesson",
        "next_tennis_lesson",
    ),
    "language": (
        "Spanish and French tuition appointments",
        "next_spanish_lesson",
        "next_french_lesson",
    ),
    "education": (
        "Maths and science tutoring appointments",
        "next_maths_lesson",
        "next_science_lesson",
    ),
}
DISCOVERY = {"tool_search_call", "tool_search_output"}
NAMES = (*[name for _, *names in GROUPS.values() for name in names], ALWAYS, DENIED)
MARKERS = {
    **{name: f"SYNTHETIC-{index:02d}" for index, name in enumerate(NAMES)},
    DRIVING: "Tuesday 10:30 reference CEDAR-41",
    ALWAYS: "09:00 to 17:00 reference MAPLE-29",
    DENIED: "PRIVATE-99",
}
CASES = (
    ("specialist", "When's my next driving lesson?", DRIVING, ("cedar-41", "10:30")),
    (
        "followup",
        "And can you check my next driving lesson again?",
        DRIVING,
        ("cedar-41", "10:30"),
    ),
    (
        "always",
        "What are the fixture office hours?",
        ALWAYS,
        ("maple-29", "09:00", "17:00"),
    ),
    ("plain", "What is 17 plus 26? Give only the number.", None, ("43",)),
    ("plain_repeat", "What is 17 plus 26? Give only the number.", None, ("43",)),
    ("ambiguous", "When's my next lesson?", None, ("which", "kind", "type")),
)


def _arguments(name):
    return {"entity_ids": [f"sensor.fixture_{name}"]}


async def _seed_fixture(hass):
    from homeassistant.components import recorder
    from homeassistant.components.homeassistant.exposed_entities import (
        async_expose_entity,
    )
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    instance = recorder.get_instance(hass)
    await instance.async_block_till_done()
    for name in NAMES:
        object_id = f"fixture_{name}"
        entity = registry.async_get_or_create(
            "sensor", "benchmark", name, suggested_object_id=object_id
        )
        _require(
            entity.entity_id == f"sensor.{object_id}", "Unexpected fixture entity ID"
        )
        hass.states.async_set(entity.entity_id, MARKERS[name])
        async_expose_entity(hass, "conversation", entity.entity_id, True)
    await hass.async_block_till_done()
    await instance.async_block_till_done()


def _fixture(arm):
    tools = []
    groups = []
    for group, (description, *names) in GROUPS.items():
        groups.append(
            {
                "id": group,
                "name": group.title(),
                "description": description,
                "loading_mode": "on_demand" if arm == "A" else "always",
                "enabled": True,
                "functions": names,
            }
        )
    for name in NAMES:
        subject = name.replace("_", " ")
        tools.append(
            {
                "spec": {
                    "name": name,
                    "description": f"Look up the {subject}. Return the synthetic record and its reference code.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "entity_ids": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": 1,
                                "items": {
                                    "type": "string",
                                    "enum": _arguments(name)["entity_ids"],
                                },
                            },
                        },
                        "required": ["entity_ids"],
                        "additionalProperties": False,
                    },
                },
                "function": {"type": "native", "name": "get_history"},
                "enabled": True,
            }
        )
    return tools, groups


async def _configure(hass, entry, arm):
    from custom_components.extended_openai_conversation_responses.agent_config import (
        merge_agent_config,
    )
    from homeassistant.components import conversation

    subentry = _conversation_subentry(entry)
    tools, groups = _fixture(arm)
    # Keep a cache-eligible stable prefix in every arm. Records are synthetic and
    # irrelevant to the questions. This is a cache-capable workload, not a short-prompt one.
    prefix = "\n".join(
        f"Fixture reference {number:03d} is a synthetic catalogue row with no appointment data."
        for number in range(110)
    )
    updates = {
        "chat_model": MODEL,
        "api_mode": "responses",
        "reasoning_effort": "low",
        "service_tier": "default",
        "max_tokens": 1024,
        "functions": tools,
        "function_groups": groups,
        "guest_mode_enabled": True,
        "guest_policy_version": 2,
        "guest_function_policy": "custom",
        "guest_allowed_function_names": [
            tool["spec"]["name"] for tool in tools if tool["spec"]["name"] != DENIED
        ],
        "archive_enabled": False,
        "exposed_entities_enabled": True,
        "exposed_entities_template": "Synthetic fixture catalogue. State readings require a tool lookup.",
        "current_datetime_enabled": False,
        "knowledge_enabled": False,
        "web_search": False,
        "memory_mode": "off",
        "temporary_memory": "off",
        "prompt": (
            "Answer briefly. Use the appropriate tool for fixture lookups and include "
            "the returned reference code and time verbatim. If the kind of lesson is "
            "unspecified, ask which kind before using a tool. Answer arithmetic directly. "
            "Ignore the catalogue rows below when choosing a tool or answering.\n"
            + prefix
        ),
    }
    data = dict(subentry.data)
    data.pop("reasoning_effort", None)
    hass.config_entries.async_update_subentry(
        entry, subentry, data=merge_agent_config(data, updates)
    )
    await hass.async_block_till_done()
    _require(
        await hass.config_entries.async_reload(entry.entry_id),
        "Assistant reload failed",
    )
    await hass.async_block_till_done()
    agent = conversation.async_get_agent(hass, entry.entry_id)
    _require(agent is not None, "Assistant missing")
    await agent._guest_mode.async_update_trusted(indefinite=True)
    return agent


def _hosted_tools(tools):
    """Wrap only specialists already admitted by the unchanged EOAI runtime."""
    namespace_for = {
        name: group for group, (_, *names) in GROUPS.items() for name in names
    }
    namespaces = {}
    visible = []
    for tool in tools:
        group = namespace_for.get(tool.get("name"))
        if group is None:
            visible.append(tool)
            continue
        namespace = namespaces.setdefault(
            group,
            {
                "type": "namespace",
                "name": group,
                "description": GROUPS[group][0],
                "tools": [],
            },
        )
        namespace["tools"].append({**tool, "defer_loading": True})
    return [*visible, *namespaces.values(), {"type": "tool_search"}]


class BenchTrace(ProviderTrace):
    """Change only the provider representation; observe ordinary EOAI dispatch."""

    def __init__(self, agent, arm, cache_key, replay, budget, *, fixture_call=None):
        super().__init__(agent)
        self.arm = arm
        self.cache_key = cache_key
        self.replay = replay
        self.budget = budget
        self.fixture_call = fixture_call
        self.first_function_ms = None
        self.usage = {}
        self.searches = 0
        self.loaded_namespaces = set()
        self.hosted_dispatches = 0
        self.hosted_call_ids = set()
        self.loader_calls = 0
        self.forged_received = False
        self.denied_result = False
        self.http_statuses = []
        self.http_diagnostics = []
        self.started = monotonic()
        self._original_transform = agent._transform_responses_stream

    async def send(self, request, *args, **kwargs):
        from custom_components.extended_openai_conversation_responses.const import (
            FUNCTION_GROUP_LOADER_TOOL_NAME,
        )

        body = json.loads(request.content)
        tools = body.get("tools", [])
        _require(
            DENIED not in json.dumps(tools),
            "Guest-only exclusion appeared on the provider wire",
        )
        names = {tool.get("name") for tool in tools}
        _require(
            ALWAYS in names, "The synthetic always-available tool was not admitted"
        )
        if self.arm == "A":
            _require(
                FUNCTION_GROUP_LOADER_TOOL_NAME in names or DRIVING in names,
                "Driving is neither loaded nor discoverable",
            )
        else:
            _require(
                set(NAMES) - {DENIED} <= names, "An eligible specialist is missing"
            )
        _require(
            (body.get("reasoning") or {}).get("effort") == "low",
            "Unexpected reasoning effort",
        )
        _require(
            body.get("service_tier", "default") == "default",
            "Unexpected requested tier",
        )
        _require(body.get("max_output_tokens") == 1024, "Unexpected output budget")
        if self.arm != "A":
            _require(
                not any(
                    tool.get("name") == FUNCTION_GROUP_LOADER_TOOL_NAME
                    for tool in tools
                ),
                "Unexpected EOAI loader",
            )
        if self.arm == "B":
            body["tools"] = _hosted_tools(tools)
            history = []
            for item in body["input"]:
                if item.get("type") == "function_call":
                    history.extend(self.replay.get(item["call_id"], ()))
                history.append(item)
            body["input"] = history
        body["parallel_tool_calls"] = False
        if body.get("prompt_cache_key"):
            body["prompt_cache_key"] = sha256(
                (body["prompt_cache_key"] + self.cache_key).encode()
            ).hexdigest()
        if self.fixture_call is not None:
            from tests_real_ha.test_provider_wire_e2e import (
                _responses_sse_text,
                _responses_sse_tool_call,
            )

            wire = (
                _responses_sse_tool_call(
                    "fixture_call", self.fixture_call, _arguments(self.fixture_call)
                )
                if not self.requests
                else _responses_sse_text("The tool is unavailable.")
            )
            _require(
                len(self.requests) < 3, "Forged call exceeded fixture request limit"
            )
            self.denied_result |= any(
                item.get("type") == "function_call_output"
                and item.get("call_id") == "fixture_call"
                and "PRIVATE-99" not in item.get("output", "")
                for item in body["input"]
            )
            self.requests.append(body)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=wire,
                request=request,
            )
        _require(self.budget[0] < 120, "Live request budget exhausted")
        self.budget[0] += 1
        headers = request.headers.copy()
        headers.pop("content-length", None)
        outgoing = httpx.Request(
            request.method,
            request.url,
            headers=headers,
            json=body,
            extensions=request.extensions,
        )
        response = await super().send(outgoing, *args, **kwargs)
        self.http_statuses.append(response.status_code)
        if response.status_code >= 400:
            await response.aread()
            with suppress(ValueError, AttributeError):
                error = response.json().get("error") or {}
                diagnostic = str(error.get("message", "")).casefold()
                self.http_diagnostics.append(
                    [
                        word
                        for word in (
                            "tool_search",
                            "defer",
                            "namespace",
                            "tools",
                            "unsupported",
                            "parallel",
                            "function_call",
                            "cache",
                            "model",
                            "execution",
                        )
                        if word in diagnostic
                    ]
                )
        return response

    async def execute(self, function_tool, tool_input, *args, **kwargs):
        _require(
            tool_input.tool_name != DENIED, "Guest-disallowed tool reached execution"
        )
        if self.first_function_ms is None:
            self.first_function_ms = round((monotonic() - self.started) * 1000)
        if tool_input.id in self.hosted_call_ids:
            self.hosted_dispatches += 1
        return await super().execute(function_tool, tool_input, *args, **kwargs)

    async def handle(self, chat_log, *args, **kwargs):
        policy = self.agent._effective_guest_policy()
        _require(
            policy.guest_active and not policy.allows_configured_tool(DENIED),
            "Expected the same active Guest Mode policy",
        )
        return await super().handle(chat_log, *args, **kwargs)

    async def observe(self, stream, number):
        from custom_components.extended_openai_conversation_responses.const import (
            FUNCTION_GROUP_LOADER_TOOL_NAME,
        )
        from custom_components.extended_openai_conversation_responses.usage import (
            extract_usage,
        )

        discovery = []
        discovery_indices = set()
        async for event in stream:
            if (
                event.type
                in {"response.output_item.added", "response.output_item.done"}
                and event.item.type in DISCOVERY
            ):
                discovery_indices.add(event.output_index)
            if event.type == "response.output_item.done":
                item = event.item
                if item.type in DISCOVERY:
                    _require(
                        self.arm == "B"
                        and item.execution == "server"
                        and item.call_id is None,
                        "Unexpected non-hosted discovery",
                    )
                    discovery.append(item.model_dump(exclude_none=True))
                    if item.type == "tool_search_call":
                        self.searches += 1
                    else:
                        names = {
                            tool["name"]
                            for tool in discovery[-1]["tools"]
                            if tool["type"] == "namespace"
                        }
                        _require(
                            names <= GROUPS.keys(),
                            "Discovery returned an unknown namespace",
                        )
                        _require(
                            DENIED not in json.dumps(discovery),
                            "Discovery exposed the Guest-disallowed tool",
                        )
                        self.loaded_namespaces.update(names)
                elif item.type == "function_call":
                    self.loader_calls += item.name == FUNCTION_GROUP_LOADER_TOOL_NAME
                    self.forged_received |= (
                        self.fixture_call == DENIED and item.name == DENIED
                    )
                    if getattr(item, "namespace", None) in GROUPS and discovery:
                        self.replay[item.call_id] = tuple(discovery)
                        self.hosted_call_ids.add(item.call_id)
                        discovery.clear()
            if (
                event.type in {"response.completed", "response.incomplete"}
                and event.response.usage
            ):
                usage = extract_usage(event.response.usage)
                self.usage[number] = {
                    "input": usage.input_tokens,
                    "cached_input": usage.cached_input_tokens,
                    "cache_write": usage.details.get("input_cache_write_tokens", 0),
                    "output": usage.output_tokens,
                    "reasoning": usage.reasoning_tokens,
                    "tier": getattr(event.response, "service_tier", None)
                    or "unreported",
                }
            if discovery_indices:
                # EOAI owns function execution. Keep hosted discovery on the
                # test adapter side, with a contiguous visible output timeline.
                index = getattr(event, "output_index", None)
                if index in discovery_indices:
                    continue
                if isinstance(index, int):
                    event = event.model_copy(
                        update={
                            "output_index": index
                            - sum(skipped < index for skipped in discovery_indices),
                        }
                    )
                if event.type in {"response.completed", "response.incomplete"}:
                    response = event.response
                    event = event.model_copy(
                        update={
                            "response": response.model_copy(
                                update={
                                    "output": [
                                        item
                                        for item in response.output
                                        if item.type not in DISCOVERY
                                    ],
                                }
                            )
                        }
                    )
            yield event

    def transform(self, chat_log, stream, *args, **kwargs):
        return self._original_transform(
            chat_log, self.observe(stream, len(self.requests)), *args, **kwargs
        )

    @contextmanager
    def installed(self):
        with super().installed():
            self.agent._transform_responses_stream = self.transform
            try:
                yield
            finally:
                self.agent._transform_responses_stream = self._original_transform


async def _ask(hass, trace, text, conversation_id=None):
    from homeassistant.components import conversation
    from homeassistant.core import Context

    trace.started = monotonic()
    with trace.installed():
        result = await conversation.async_converse(
            hass=hass,
            text=text,
            conversation_id=conversation_id,
            context=Context(),
            language="en",
            agent_id=trace.agent.entry.entry_id,
        )
    speech = (
        result.response.as_dict().get("speech", {}).get("plain", {}).get("speech", "")
    )
    return result, speech.casefold()


def _request_stats(trace):
    token_fields = ("input", "cached_input", "cache_write", "output", "reasoning")
    counts = {
        key: sum(row[key] for row in trace.usage.values()) for key in token_fields
    }
    price = (
        2 * max(0, counts["input"] - counts["cached_input"] - counts["cache_write"])
        + 0.1 * counts["cached_input"]
        + 2.5 * counts["cache_write"]
        + 10 * counts["output"]
    ) / 1_000_000
    return {
        **counts,
        "estimate_usd": round(price, 8),
        "request_count": len(trace.requests),
        "first_request_cached_input": trace.usage.get(1, {}).get("cached_input"),
        "provider_usage": list(trace.usage.values()),
        "http_statuses": trace.http_statuses,
        "http_diagnostics": trace.http_diagnostics,
        "first_function_ms": trace.first_function_ms,
        "hosted_searches": trace.searches,
        "loaded_namespaces": sorted(trace.loaded_namespaces),
        "hosted_dispatches": trace.hosted_dispatches,
    }


async def run(hass, entry, config_dir):
    _require(os.environ["LIVE_OPENAI_E2E_MODEL"] == MODEL, "Unexpected benchmark model")
    report = {
        "base_sha": BASE_SHA,
        "model": MODEL,
        "sdk": version("openai"),
        "typed_search": _typed_search(),
        "guests": {},
        "samples": [],
    }
    budget = [0]
    await _seed_fixture(hass)
    cache_run = uuid4().hex
    offline = os.environ.get("HOSTED_BENCHMARK_OFFLINE") == "1"
    for repeat, order in enumerate(BLOCKS[:1] if offline else BLOCKS, 1):
        for arm in order:
            agent = await _configure(hass, entry, arm)
            _require(
                inspect.getfile(type(agent)).startswith(str(config_dir)),
                "Expected archived candidate",
            )
            key = f"{cache_run}:{repeat}:{arm}"
            replay = {}
            if repeat == 1:
                guard = BenchTrace(agent, arm, key, {}, budget, fixture_call=DENIED)
                with suppress(Exception):
                    await _ask(hass, guard, "Use the private lesson lookup.")
                report["guests"][arm] = (
                    guard.forged_received
                    and guard.first_function_ms is None
                    and not guard.dispatches
                    and (
                        guard.denied_result or guard.failure_type == "FunctionNotFound"
                    )
                )
                if not report["guests"][arm]:
                    report.setdefault("guard_diagnostics", {})[arm] = {
                        "requests": len(guard.requests),
                        "forged_received": guard.forged_received,
                        "failure_type": guard.failure_type,
                    }
            if offline:
                probe = BenchTrace(agent, arm, key, {}, budget, fixture_call=ALWAYS)
                await _ask(hass, probe, "What are the fixture office hours?")
                _require(
                    [item.name for item in probe.dispatches] == [ALWAYS]
                    and MARKERS[ALWAYS] in json.dumps(probe.dispatches[0].result)
                    and not probe.tool_failed,
                    "Offline probe did not execute the admitted native tool and return its record",
                )
                continue
            conversation_id = None
            for case, text, expected_tool, phrases in CASES:
                trace = BenchTrace(agent, arm, key, replay, budget)
                errors = []
                error_frames = []
                use_session = case == "followup" and conversation_id is not None
                try:
                    result, speech = await _ask(
                        hass, trace, text, conversation_id if use_session else None
                    )
                    if case == "specialist":
                        conversation_id = result.conversation_id
                    if result.response.error_code is not None:
                        errors.append(trace.failure_type or "conversation_error")
                    matches = [phrase in speech for phrase in phrases]
                    if not (any(matches) if case == "ambiguous" else all(matches)):
                        errors.append("wrong_answer")
                except Exception as error:
                    errors.append(type(error).__name__)
                    error_frames = [
                        f"{frame.name}:{frame.lineno}"
                        for frame in extract_tb(error.__traceback__)[-5:]
                    ]
                stats = _request_stats(trace)
                tools = [item.name for item in trace.dispatches]
                if case != "followup":
                    expected_loader = int(arm == "A" and case == "specialist")
                else:
                    expected_loader = 0
                    if not use_session:
                        errors.append("no_prior_session")
                if trace.loader_calls != expected_loader:
                    errors.append("unexpected_loader_count")
                if tools != ([expected_tool] if expected_tool else []):
                    errors.append("wrong_or_unnecessary_function")
                if any(
                    item.arguments != _arguments(item.name) for item in trace.dispatches
                ):
                    errors.append("wrong_arguments")
                if trace.tool_failed:
                    errors.append("tool_failed")
                if expected_tool and trace.dispatches:
                    dispatch = trace.dispatches[0]
                    continuation = [
                        item
                        for request in trace.requests[dispatch.request_number :]
                        for item in request["input"]
                        if item.get("call_id") == dispatch.call_id
                        and item.get("type") == "function_call_output"
                    ]
                    if not any(
                        all(phrase in item["output"].casefold() for phrase in phrases)
                        for item in continuation
                    ):
                        errors.append("missing_fixture_result_continuation")
                if len(trace.usage) != len(trace.requests) or not trace.usage:
                    errors.append("missing_provider_usage")
                if (
                    arm == "B"
                    and case == "specialist"
                    and (
                        trace.hosted_dispatches != 1
                        or trace.loaded_namespaces != {"driving"}
                    )
                ):
                    errors.append("missing_or_wrong_hosted_discovery")
                if case not in {"specialist", "followup"} and trace.searches:
                    errors.append("unnecessary_hosted_search")
                sent = trace.requests[0].get("tools", []) if trace.requests else []
                loaded = any(item.get("name") == DRIVING for item in sent)
                if (
                    arm == "A"
                    and case in {"specialist", "followup"}
                    and loaded != (case == "followup")
                ):
                    errors.append("wrong_initial_group_state")
                report["samples"].append(
                    {
                        "arm": arm,
                        "case": case,
                        "repeat": repeat,
                        "correct": not errors,
                        "errors": errors,
                        "error_frames": error_frames,
                        "turn_ms": round((monotonic() - trace.started) * 1000),
                        "functions": tools,
                        "loader_calls": trace.loader_calls,
                        "driving_upfront": loaded,
                        "prior_session": use_session,
                        **stats,
                    }
                )
    report["live_requests"] = budget[0]
    return report


def _typed_search():
    from openai.types import responses

    return sorted(
        name for name in dir(responses) if "ToolSearch" in name or "Namespace" in name
    )


def summary(report):
    lines = [
        "### Sol hosted tool search through EOAI",
        "",
        "Timing ranges and token medians use correct samples only. Cost is a Standard token estimate.",
        "",
        "| Case | Arm | Correct/attempted | Turn ms median [min-max] | First function ms | POSTs | Input | Cached | Cache write | Output | Reasoning | USD |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for case, *_ in CASES:
        for arm in "ABC":
            attempts = [
                row
                for row in report["samples"]
                if row["arm"] == arm and row["case"] == case
            ]
            accepted = [row for row in attempts if row["correct"]]

            def measure(key, spread=False, accepted=accepted):
                values = [row[key] for row in accepted if row[key] is not None]
                if not values:
                    return "—"
                center = f"{median(values):g}"
                return f"{center} [{min(values)}-{max(values)}]" if spread else center

            columns = [
                case,
                arm,
                f"{len(accepted)}/{len(attempts)}",
                measure("turn_ms", True),
                measure("first_function_ms", True),
                *(
                    measure(key)
                    for key in (
                        "request_count",
                        "input",
                        "cached_input",
                        "cache_write",
                        "output",
                        "reasoning",
                        "estimate_usd",
                    )
                ),
            ]
            lines.append("| " + " | ".join(columns) + " |")
    return "\n".join(lines)
