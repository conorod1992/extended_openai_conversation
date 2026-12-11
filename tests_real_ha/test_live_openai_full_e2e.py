"""Manual live OpenAI journeys through a fresh Home Assistant process."""

from __future__ import annotations

import asyncio
from base64 import b64decode
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime
from importlib.metadata import version
import inspect
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tarfile
from time import monotonic
from traceback import extract_tb
from typing import Any
from uuid import uuid4

import yaml

from ci.live_openai_evidence import (
    CACHE_JOURNEY,
    LIVE_OPENAI_REPORT,
    LIVE_OPENAI_SCHEMA,
    live_openai_journeys,
)

DOMAIN = "extended_openai_conversation_responses"
_CHILD_ENV = "LIVE_OPENAI_E2E_CHILD"
_CONFIG_DIR_ENV = "LIVE_OPENAI_E2E_CONFIG_DIR"
_MODEL_ENV = "LIVE_OPENAI_E2E_MODEL"
_PROFILE_ENV = "LIVE_OPENAI_E2E_PROFILE"
_CAMERA_PROFILE = "camera"
_API_KEY_ENV = "OPENAI_API_KEY"
_REPORT_ENV = "LIVE_OPENAI_E2E_REPORT"
_SHA_ENV = "LIVE_OPENAI_E2E_CHECKOUT_SHA"
_MAX_REQUESTS = 3
_JOURNEY_TIMEOUT = 75
_CHILD_TIMEOUT = 960

_TOOL_NAME = "fetch_live_acceptance_marker"
_TOOL_MARKER = "EOAI_LIVE_TOOL_RESULT_7F3A"
_KNOWLEDGE_MARKER = "EOAI_LIVE_KNOWLEDGE_CODE_K9Q2"
_STATE_TOOL = "get_attributes"
_LIGHTS = {"light.live_acceptance_alpha": "on", "light.live_acceptance_beta": "off"}
_SECOND_LIGHT = "light.live_acceptance_beta"
_CACHE_QUESTION = "How many lights are on?"

if not os.environ.get(_CHILD_ENV):
    import pytest

    pytestmark = pytest.mark.skipif(
        not os.environ.get(_API_KEY_ENV) or not os.environ.get(_MODEL_ENV),
        reason="manual live OpenAI acceptance only",
    )


class JourneyFailure(AssertionError):
    """A fixed diagnostic safe to include in a CI report."""


def _require(condition: Any, detail: str) -> None:
    if not condition:
        raise JourneyFailure(detail)


def _conversation_subentry(entry: Any) -> Any:
    return next(
        item
        for item in entry.subentries.values()
        if item.subentry_type == "conversation"
    )


def _raw_client(agent: Any) -> Any:
    client = agent._client
    while hasattr(client, "_delegate"):
        client = client._delegate
    return client


def _provider_issue(error: Exception) -> str | None:
    from openai import OpenAIError

    from custom_components.extended_openai_conversation_responses.provider_errors import (
        provider_failure_category,
    )

    if not isinstance(error, OpenAIError):
        return None
    category = provider_failure_category(error)
    if category in {
        "provider_rate_limited",
        "provider_unavailable",
        "cannot_connect",
        "insufficient_quota",
    }:
        return category
    # In-stream errors can omit an HTTP status. Only accept explicit outage codes.
    return {
        "rate_limit_exceeded": "provider_rate_limited",
        "server_error": "provider_unavailable",
        "service_unavailable": "provider_unavailable",
    }.get(getattr(error, "code", None))


@dataclass
class Dispatch:
    name: str
    call_id: str
    arguments: dict[str, Any]
    request_number: int
    result: Any = None


class ProviderTrace:
    """Observe requests and completed production output in memory."""

    def __init__(self, agent: Any) -> None:
        self.agent = agent
        self.requests: list[dict[str, Any]] = []
        self.dispatches: list[Dispatch] = []
        self.hosted_search_ids: set[str] = set()
        self.provider_issue: str | None = None
        self.failure_type: str | None = None
        self.tool_failed = False
        self._sdk = _raw_client(agent)
        self._http = self._sdk._client
        self._original_send = self._http.send
        self._original_execute = agent._execute_function_tool
        self._original_handle = agent._async_handle_chat_log

    async def send(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        _require(len(self.requests) < _MAX_REQUESTS, "Provider request budget exceeded")
        _require(request.url.path == "/v1/responses", "Unexpected provider endpoint")
        body = json.loads(request.content)
        _require(
            body.get("model") == os.environ[_MODEL_ENV]
            and body.get("stream") is True
            and body.get("store") is False,
            "Expected the selected model with stateless Responses streaming",
        )
        self.requests.append(body)
        return await self._original_send(request, *args, **kwargs)

    async def execute(
        self, function_tool: Any, tool_input: Any, *args: Any, **kwargs: Any
    ) -> Any:
        from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
            tool_result_data,
            tool_result_has_execution_error,
        )

        dispatch = Dispatch(
            tool_input.tool_name,
            tool_input.id,
            deepcopy(tool_input.tool_args),
            len(self.requests),
        )
        self.dispatches.append(dispatch)
        try:
            result = await self._original_execute(
                function_tool, tool_input, *args, **kwargs
            )
        except Exception:
            self.tool_failed = True
            raise
        dispatch.result = tool_result_data(result)
        self.tool_failed |= tool_result_has_execution_error(result)
        return result

    async def handle(self, chat_log: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            result = await self._original_handle(chat_log, *args, **kwargs)
        except Exception as error:
            self.failure_type = type(error).__name__
            self.provider_issue = _provider_issue(error)
            raise
        for item in chat_log.content:
            native = getattr(item, "native", None)
            if (
                getattr(native, "type", None) == "web_search_call"
                and getattr(native, "status", None) == "completed"
                and (search_id := getattr(native, "id", None))
            ):
                self.hosted_search_ids.add(search_id)
        return result

    @contextmanager
    def installed(self):
        retries = self._sdk.max_retries
        self._sdk.max_retries = 0
        self._http.send = self.send
        self.agent._execute_function_tool = self.execute
        self.agent._async_handle_chat_log = self.handle
        try:
            yield
        finally:
            self._sdk.max_retries = retries
            self._http.send = self._original_send
            self.agent._execute_function_tool = self._original_execute
            self.agent._async_handle_chat_log = self._original_handle

    def prove_tool_turn(self, name: str) -> tuple[Dispatch, Any]:
        _require(
            [entry.name for entry in self.dispatches] == [name],
            "Unexpected tool dispatches",
        )
        dispatch = self.dispatches[0]
        _require(
            not self.hosted_search_ids,
            "Unexpected hosted search in a local tool journey",
        )
        _require(
            dispatch.request_number == 1 and len(self.requests) == 2,
            "Expected one provider continuation immediately after dispatch",
        )
        first, follow_up = self.requests
        _require(
            any(
                tool.get("type") == "function" and tool.get("name") == name
                for tool in first["tools"]
            ),
            "Tool was absent from the initial Responses request",
        )
        items = [
            item
            for item in follow_up["input"]
            if item.get("call_id") == dispatch.call_id
        ]
        _require(
            [item.get("type") for item in items]
            == ["function_call", "function_call_output"],
            "Expected one matching call and result in the next provider request",
        )
        call, result = items
        _require(
            call.get("name") == name
            and json.loads(call["arguments"]) == dispatch.arguments,
            "Continuation call did not match the executed tool arguments",
        )
        return dispatch, json.loads(result["output"])


async def _create_entry(hass: Any) -> Any:
    from custom_components.extended_openai_conversation_responses import const
    from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
    from homeassistant.const import CONF_API_KEY, CONF_NAME
    from homeassistant.data_entry_flow import FlowResultType

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_NAME: "Live OpenAI End-to-End", const.CONF_API_PROVIDER: "openai"},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "openai_credentials"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_API_KEY: os.environ[_API_KEY_ENV], "advanced_provider_settings": True},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "openai_advanced"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {const.CONF_SKIP_AUTHENTICATION: True},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entry = result["result"]
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


def _function_tool(
    name: str, description: str, properties: dict, template: str
) -> dict:
    return {
        "spec": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(properties),
                "additionalProperties": False,
            },
        },
        "function": {"type": "template", "value_template": template},
        "enabled": True,
    }


async def _configure_agent(
    hass: Any,
    entry: Any,
    *,
    cache_namespace: str | None = None,
    camera_turn: bool = False,
) -> tuple[Any, str]:
    from custom_components.extended_openai_conversation_responses import (
        agent_config,
        const,
    )
    from custom_components.extended_openai_conversation_responses.model_capabilities import (
        capability_allowed,
        get_model_capabilities,
        reasoning_efforts_for_api,
    )
    from homeassistant.components import conversation

    subentry = _conversation_subentry(entry)
    model = os.environ[_MODEL_ENV]
    api_mode = const.API_MODE_RESPONSES
    capabilities = get_model_capabilities(model)
    effort = capabilities.get("recommended_profile", {}).get("reasoning_effort")
    efforts = reasoning_efforts_for_api(model, api_mode)
    _require(
        capabilities.get("api", {}).get(api_mode)
        and capabilities.get("streaming")
        and (not efforts or effort in efforts)
        and all(
            capability_allowed(model, tool, api_mode, effort=effort)
            for tool in ("function", "web_search")
        ),
        "Model does not support the required streaming Responses profile",
    )
    marker = _function_tool(
        _TOOL_NAME,
        "Return the deterministic live acceptance marker.",
        {},
        _TOOL_MARKER,
    )
    state = _function_tool(
        _STATE_TOOL,
        "Read current Home Assistant states for the specified exposed entities.",
        {"entity_id": {"type": "array", "items": {"type": "string"}}},
        "{ {% for id in entity_id %}{{ id | to_json }}: {{ states(id) | to_json }}"
        "{{ ',' if not loop.last }}{% endfor %} }",
    )
    updates = {
        const.CONF_API_MODE: api_mode,
        const.CONF_CHAT_MODEL: model,
        const.CONF_MAX_TOKENS: 1024,
        const.CONF_FUNCTION_TOOLS: yaml.safe_dump([marker, state], sort_keys=False),
        const.CONF_EXPOSED_ENTITIES_ENABLED: True,
        const.CONF_KNOWLEDGE_ENABLED: True,
        const.CONF_MEMORY_MODE: const.MEMORY_MODE_MANUAL,
        const.CONF_MEMORY_RETRIEVAL_MODE: const.MEMORY_RETRIEVAL_LEXICAL,
        const.CONF_TEMPORARY_MEMORY: const.TEMPORARY_MEMORY_OFF,
        const.CONF_WEB_SEARCH: True,
        const.CONF_WEB_SEARCH_CONTEXT: "low",
        const.CONF_PROMPT: (
            "You are running a bounded integration acceptance test. "
            "Follow explicit requests to use available EOAI tools. "
            "Keep final answers concise and preserve acceptance markers exactly."
        ),
    }
    if camera_turn:
        updates.update(
            {
                const.CONF_CAMERA_INSPECTION: True,
                const.CONF_KNOWLEDGE_ENABLED: False,
                const.CONF_MEMORY_MODE: const.MEMORY_MODE_OFF,
                const.CONF_WEB_SEARCH: False,
                const.CONF_PROMPT: (
                    "You are a Home Assistant voice assistant. Use the camera inspection "
                    "tool when the user asks what is visible at a named camera location. "
                    "Keep your answer concise and preserve visible codes exactly."
                ),
            }
        )
    if cache_namespace is not None:
        # A literal prompt goes through production rendering and key generation.
        # The fixture records bring the prefix past the provider's 1,024-token floor.
        records = "\n".join(
            f"Record {number:04}: synthetic acceptance fixture reference for cache validation."
            for number in range(120)
        )
        updates.update(
            {
                const.CONF_CURRENT_DATETIME_ENABLED: True,
                const.CONF_CURRENT_DATETIME_TEMPLATE: "",
                const.CONF_EXPOSED_ENTITIES_TEMPLATE: "",
                const.CONF_PROMPT: (
                    f"Cache acceptance attempt {cache_namespace}.\n"
                    "For the light count, use the states in Available Devices. "
                    "Answer with only the count as a digit. Do not call tools. "
                    "Ignore the synthetic reference records below.\n"
                    f"{records}"
                ),
            }
        )
    data = dict(subentry.data)
    data.pop(const.CONF_REASONING_EFFORT, None)
    if effort is not None:
        updates[const.CONF_REASONING_EFFORT] = effort
    merged = agent_config.merge_agent_config(data, updates)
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
    return agent, effort


async def _converse(
    hass: Any, trace: ProviderTrace, user_id: str | None, text: str
) -> str:
    from homeassistant.components import conversation
    from homeassistant.core import Context

    result = await conversation.async_converse(
        hass=hass,
        text=text,
        conversation_id=None,
        context=Context(user_id=user_id),
        language="en",
        agent_id=trace.agent.entry.entry_id,
    )
    _require(
        result.response.error_code is None,
        "Home Assistant conversation returned an error",
    )
    speech = result.response.as_dict().get("speech", {}).get("plain", {}).get("speech")
    _require(isinstance(speech, str) and speech.strip(), "Missing final answer")
    return speech


def _encode_camera_stream(frame: bytes, path: Path) -> None:
    import av
    from PIL import Image

    with Image.open(BytesIO(frame)) as image, av.open(str(path), mode="w") as video:
        stream = video.add_stream("libx264", rate=8)
        stream.width, stream.height = image.size
        stream.pix_fmt = "yuv420p"
        stream.options = {"g": "8", "tune": "zerolatency"}
        for _ in range(24):
            for packet in stream.encode(av.VideoFrame.from_image(image)):
                video.mux(packet)
        for packet in stream.encode():
            video.mux(packet)


async def _unsigned_assist_intent(hass: Any, agent: Any, text: str) -> str:
    """Run Core's Assist intent stage on a synthetic, unauthenticated transcript."""
    from homeassistant.components.assist_pipeline.pipeline import (
        PipelineEventType,
        PipelineInput,
        PipelineRun,
        PipelineStage,
        async_get_pipeline,
    )
    from homeassistant.core import Context
    from homeassistant.helpers import chat_session

    events = []
    session_options = (
        {"context": None}
        if "context"
        in inspect.signature(chat_session.async_get_chat_session).parameters
        else {}
    )
    with chat_session.async_get_chat_session(hass, **session_options) as session:
        run = PipelineRun(
            hass=hass,
            context=Context(),
            pipeline=replace(
                async_get_pipeline(hass),
                conversation_engine=agent.entity_id,
                conversation_language="en",
                prefer_local_intents=False,
            ),
            start_stage=PipelineStage.INTENT,
            end_stage=PipelineStage.INTENT,
            event_callback=events.append,
        )
        await PipelineInput(run=run, session=session, intent_input=text).execute(
            validate=True
        )
    _require(
        not any(event.type == PipelineEventType.ERROR for event in events),
        "Assist intent pipeline returned an error",
    )
    (end,) = [event for event in events if event.type == PipelineEventType.INTENT_END]
    return end.data["intent_output"]["response"]["speech"]["plain"]["speech"]


async def _camera_journeys(hass: Any, agent: Any) -> dict[str, Any]:
    """Use Core's native and stream-backed snapshot paths with synthetic media."""
    from ci.probe_camera_continuation import synthetic_frame
    from custom_components.extended_openai_conversation_responses.camera_inspection import (
        CAMERA_TOOL,
    )
    from custom_components.extended_openai_conversation_responses.debug import (
        get_debug_manager,
    )
    from homeassistant.auth.const import GROUP_ID_ADMIN
    from homeassistant.components import camera
    from homeassistant.components.homeassistant.exposed_entities import (
        async_expose_entity,
        async_should_expose,
    )

    class FixtureCamera(camera.Camera):
        _attr_should_poll = False

        def __init__(self, name: str, jpeg: bytes, stream_url: str | None) -> None:
            super().__init__()
            self._attr_name = name
            self._attr_unique_id = name
            self._attr_supported_features = (
                camera.CameraEntityFeature.STREAM
                if stream_url
                else camera.CameraEntityFeature(0)
            )
            self.jpeg = jpeg
            self.stream_url = stream_url
            self.native_fetches = 0

        @property
        def use_stream_for_stills(self) -> bool:
            return self.stream_url is not None

        async def async_camera_image(self, width=None, height=None):
            self.native_fetches += 1
            return self.jpeg

        async def stream_source(self):
            return self.stream_url

    user = await hass.auth.async_create_user(
        "Live synthetic camera tester", group_ids=[GROUP_ID_ADMIN]
    )
    debug = get_debug_manager(hass, agent.entry.entry_id, agent.subentry.subentry_id)
    debug.configure(enabled=True, capture_camera_frames=True)
    outcomes = {}
    for location, stream_backed in (("Front Door", False), ("Side Door", True)):
        marker = uuid4().hex[:5].upper()
        frame = synthetic_frame(marker)
        stream_path = None
        stream_url = None
        if stream_backed:
            stream_path = Path(hass.config.path("synthetic-camera-fixture.mp4"))
            await hass.async_add_executor_job(_encode_camera_stream, frame, stream_path)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as reservation:
                reservation.bind(("127.0.0.1", 0))
                stream_url = f"udp://127.0.0.1:{reservation.getsockname()[1]}"
        fixture = FixtureCamera(f"{location} Camera", frame, stream_url)
        await hass.data[camera.DATA_COMPONENT].async_add_entities([fixture])
        await hass.async_block_till_done()
        async_expose_entity(hass, "conversation", fixture.entity_id, True)
        await hass.async_block_till_done()
        trace = ProviderTrace(agent)
        measurements: dict[str, Any] = {
            "source": "synthetic stream" if stream_backed else "synthetic native",
            "caller": "unsigned Assist intent pipeline"
            if stream_backed
            else "signed in",
        }
        captures_before = {run["debug_id"] for run in debug.summaries()}
        publisher = None
        try:
            state = hass.states.get(fixture.entity_id)
            measurements.update(
                ha_entity_state=state.state if state else None,
                assist_exposed=async_should_expose(
                    hass, "conversation", fixture.entity_id
                ),
                ha_user_can_read=user.permissions.check_entity(
                    fixture.entity_id, "read"
                ),
            )
            registered = camera.get_camera_from_entity_id(hass, fixture.entity_id)
            _require(
                registered is fixture and fixture.available,
                "Fixture camera is unavailable",
            )
            if stream_backed:
                # The public camera helper can return immediately before a cold
                # stream has a keyframe. Simulate a continuous, already-running
                # camera with a loopback-only publisher and HA's real decoder.
                publisher = await asyncio.create_subprocess_exec(
                    "ffmpeg",
                    "-nostdin",
                    "-loglevel",
                    "error",
                    "-stream_loop",
                    "-1",
                    "-re",
                    "-i",
                    str(stream_path),
                    "-c:v",
                    "copy",
                    "-f",
                    "mpegts",
                    f"{stream_url}?pkt_size=1316",
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                stream = await fixture.async_create_stream()
                _require(stream is not None, "Could not create fixture stream")
                async with asyncio.timeout(12):
                    warm_frame = await stream.async_get_image(
                        wait_for_next_keyframe=True
                    )
                _require(bool(warm_frame), "Could not warm the fixture stream")
                measurements["stream_warmed"] = True
            with trace.installed():
                started = monotonic()
                question = (
                    f"Is there a parcel at the {location}? "
                    "If you can read its label, include the five-character code."
                )
                speech = (
                    await _unsigned_assist_intent(hass, agent, question)
                    if stream_backed
                    else await _converse(hass, trace, user.id, question)
                )
                turn_ms = round((monotonic() - started) * 1000)
            measurements["duration_ms"] = turn_ms
            _require(bool(trace.requests), "No provider request")
            choices = next(
                (
                    tool
                    for tool in trace.requests[0].get("tools", [])
                    if tool.get("name") == CAMERA_TOOL
                ),
                None,
            )
            _require(choices is not None, "Camera tool was not advertised")
            measurements["offered_cameras"] = choices["parameters"]["properties"][
                "entity_id"
            ]["enum"]
            _require(
                len(trace.requests) == 2,
                "Expected two provider calls in one conversation turn",
            )
            final = trace.requests[-1]
            _require(
                not final.get("tools") and not trace.dispatches,
                "Camera answer had executable tools",
            )
            calls = [item for item in final["input"] if item.get("name") == CAMERA_TOOL]
            _require(len(calls) == 1, "Provider did not select one camera")
            (call,) = calls
            (result,) = [
                item
                for item in final["input"]
                if item.get("type") == "function_call_output"
                and item["call_id"] == call["call_id"]
            ]
            _require(
                isinstance(result["output"], list),
                "Camera tool returned a text-only receipt",
            )
            (image,) = [
                part for part in result["output"] if part["type"] == "input_image"
            ]
            prepared = b64decode(image["image_url"].split(",", 1)[1], validate=True)
            capture = debug.get_capture(debug.summaries()[0]["debug_id"])
            _require(
                capture.camera_frame is not None
                and capture.camera_frame.data == prepared,
                "Debug JPEG differs from outbound bytes",
            )
            _require(
                fixture.native_fetches == int(not stream_backed),
                "Unexpected still path",
            )
            _require(
                not stream_backed or fixture.stream is not None,
                "Core never created a camera stream",
            )
            _require(
                image["image_url"] not in json.dumps(capture.as_dict()),
                "Camera image leaked into generic Request Debugging",
            )
            _require(
                marker in speech.upper(), "Answer did not read the image-only code"
            )
            outcomes[location] = {
                **measurements,
                "status": "success",
                "provider_continuation_ms": capture.provider_requests[-1].duration_ms,
            }
        except Exception as error:
            outcomes[location] = {
                **measurements,
                "status": "failed",
                "detail": str(error)
                if isinstance(error, JourneyFailure)
                else type(error).__name__,
                "provider_failure_type": trace.failure_type,
                "provider_calls": len(trace.requests),
                "error_site": [
                    f"{Path(frame.filename).name}:{frame.lineno}:{frame.name}"
                    for frame in extract_tb(error.__traceback__)[-4:]
                ],
            }
        finally:
            if fixture.stream is not None:
                await fixture.stream.stop()
            if publisher is not None and publisher.returncode is None:
                publisher.terminate()
                try:
                    await asyncio.wait_for(publisher.wait(), timeout=5)
                except TimeoutError:
                    publisher.kill()
                    await publisher.wait()
        captures = debug.summaries()
        if (
            captures
            and captures[0]["debug_id"] not in captures_before
            and (latest := debug.get_capture(captures[0]["debug_id"]))
        ):
            outcomes[location]["camera_diagnostics"] = [
                phase
                for phase in latest.timeline
                if phase["phase"].startswith("camera_")
            ]
        outcomes[location]["native_fetches"] = fixture.native_fetches
        outcomes[location]["stream_created"] = fixture.stream is not None
    return outcomes


def _result_value(payload: Any) -> Any:
    value = payload["result"]
    return json.loads(value) if isinstance(value, str) else value


async def _journey_device(hass: Any, trace: ProviderTrace, user_id: str) -> None:
    speech = await _converse(
        hass,
        trace,
        user_id,
        "Use get_attributes once with both light.live_acceptance_alpha and "
        "light.live_acceptance_beta. Give the current states as alpha=STATE and beta=STATE.",
    )
    dispatch, wire = trace.prove_tool_turn(_STATE_TOOL)
    entities = dispatch.arguments.get("entity_id")
    _require(
        isinstance(entities, list) and sorted(entities) == sorted(_LIGHTS),
        "Wrong entities in state read",
    )
    _require(
        _result_value(dispatch.result) == _LIGHTS,
        "State tool returned incorrect values",
    )
    _require(
        _result_value(wire) == _LIGHTS, "Continuation omitted the expected light states"
    )
    states = re.findall(
        r"\b(alpha|beta)\s*[:=]\s*(on|off)\b",
        re.sub(r"[`*]", "", speech.casefold()),
    )
    expected = {entity.rsplit("_", 1)[-1]: value for entity, value in _LIGHTS.items()}
    _require(
        len(states) == len(expected) and dict(states) == expected,
        "Answer reported incorrect light states",
    )


async def _journey_tool_continuation(
    hass: Any, trace: ProviderTrace, user_id: str
) -> None:
    speech = await _converse(
        hass,
        trace,
        user_id,
        f"Call {_TOOL_NAME} exactly once. Then include the returned marker exactly in your answer.",
    )
    dispatch, wire = trace.prove_tool_turn(_TOOL_NAME)
    expected = {"result": _TOOL_MARKER}
    _require(dispatch.arguments == {}, "Marker tool received unexpected arguments")
    _require(
        dispatch.result == wire == expected,
        "Marker tool result did not reach the continuation",
    )
    _require(_TOOL_MARKER in speech, "Answer omitted the Function Tool marker")


async def _journey_memory(
    hass: Any, trace: ProviderTrace, user_id: str, marker: str
) -> None:
    speech = await _converse(
        hass,
        trace,
        user_id,
        "What is my orbital lab calibration token? Reply with the token exactly.",
    )
    _require(
        len(trace.requests) == 1
        and not trace.dispatches
        and not trace.hosted_search_ids,
        "Expected direct persistent memory recall",
    )
    instructions = [
        item
        for item in trace.requests[0]["input"]
        if item.get("role") in {"system", "developer"}
    ]
    _require(
        marker in json.dumps(instructions),
        "Seeded memory was absent from provider instructions",
    )
    _require(marker in speech, "Answer omitted the persistent memory fact")


async def _journey_knowledge(
    hass: Any, trace: ProviderTrace, user_id: str, source_id: str
) -> None:
    speech = await _converse(
        hass,
        trace,
        user_id,
        "Call knowledge_search once with query 'live retained acceptance code'. "
        "Reply with the exact code you found.",
    )
    dispatch, wire = trace.prove_tool_turn("knowledge_search")
    query = dispatch.arguments.get("query", "")
    _require(
        isinstance(query, str)
        and {"acceptance", "code"}.issubset(re.findall(r"\w+", query.casefold())),
        "Knowledge search did not query the seeded topic",
    )
    for payload in (dispatch.result, wire):
        _require(
            any(
                item["source_id"] == source_id and _KNOWLEDGE_MARKER in item["excerpt"]
                for item in _result_value(payload)["results"]
            ),
            "Seeded Knowledge result was not retrieved and forwarded",
        )
    _require(_KNOWLEDGE_MARKER in speech, "Answer omitted the Knowledge fact")


async def _journey_web_search(hass: Any, trace: ProviderTrace, user_id: str) -> None:
    speech = await _converse(
        hass,
        trace,
        user_id,
        "Use hosted web search to look up NASA's Artemis program. "
        "Give one brief sentence about its objective.",
    )
    _require(
        len(trace.requests) == 1 and not trace.dispatches,
        "Expected a hosted-only search",
    )
    _require(
        any(tool.get("type") == "web_search" for tool in trace.requests[0]["tools"]),
        "Hosted web search was absent from the request",
    )
    _require(
        1 <= len(trace.hosted_search_ids) <= 3,
        "Expected between one and three completed hosted searches",
    )
    _require(
        bool(re.search(r"\b(?:moon|lunar)\b", speech, re.IGNORECASE)),
        "Answer missed the search topic",
    )


async def _seed_journeys(hass: Any, agent: Any) -> tuple[str, str, str]:
    from homeassistant.auth.const import GROUP_ID_ADMIN
    from homeassistant.components.homeassistant.exposed_entities import (
        async_expose_entity,
    )
    from homeassistant.helpers import entity_registry as er

    user = await hass.auth.async_create_user(
        "Live OpenAI fixture user", group_ids=[GROUP_ID_ADMIN]
    )
    for entity_id, state in _LIGHTS.items():
        name = entity_id.split(".", 1)[1]
        entry = er.async_get(hass).async_get_or_create(
            "light", "live_acceptance", name, suggested_object_id=name
        )
        _require(entry.entity_id == entity_id, "Unexpected fixture light ID")
        hass.states.async_set(entry.entity_id, state, {"friendly_name": name})
        async_expose_entity(hass, "conversation", entry.entity_id, True)
    source = await agent._knowledge.async_create(
        "Live retained acceptance code",
        "Synthetic Knowledge Library fixture.",
        f"The live retained acceptance code is {_KNOWLEDGE_MARKER}.",
    )
    marker = f"CALIBRATION-{uuid4().hex[:12]}"
    saved = await agent._memory.async_add(
        user.id,
        f"My orbital lab calibration token is {marker}.",
        "preferences",
        "explicit",
    )
    _require(
        saved["status"] == "created", "Could not seed the persistent memory record"
    )
    return user.id, marker, source.source_id


class CacheProviderTrace(ProviderTrace):
    """Observe terminal usage in the SDK stream for each outbound POST."""

    def __init__(self, agent: Any) -> None:
        super().__init__(agent)
        self.usage: dict[int, dict[str, int]] = {}
        self._original_transform = agent._transform_responses_stream

    async def _observe(self, stream: Any, request_number: int):
        async for event in stream:
            if event.type == "response.completed" and event.response.usage is not None:
                _require(request_number not in self.usage, "Duplicate terminal usage")
                raw = event.response.usage.model_dump(exclude_unset=True)
                details = raw.get("input_tokens_details") or {}
                counts = {
                    "input_tokens": raw.get("input_tokens"),
                    "cached_tokens": details.get("cached_tokens"),
                    "cache_write_tokens": details.get("cache_write_tokens"),
                }
                self.usage[request_number] = {
                    key: value for key, value in counts.items() if type(value) is int
                }
            yield event

    def _transform(self, chat_log: Any, stream: Any, *args: Any, **kwargs: Any):
        observed = self._observe(stream, len(self.requests))
        return self._original_transform(chat_log, observed, *args, **kwargs)

    @contextmanager
    def installed(self):
        with super().installed():
            self.agent._transform_responses_stream = self._transform
            try:
                yield
            finally:
                self.agent._transform_responses_stream = self._original_transform


def _cache_snapshot(
    body: dict[str, Any], expected_lights: dict[str, str]
) -> tuple[str, datetime]:
    _require(
        body.get("prompt_cache_options", {}).get("mode") == "explicit"
        and body.get("prompt_cache_key")
        and body.get("tools"),
        "Expected explicit-only caching, a cache key and ordered tools",
    )
    first, *history = body["input"]
    _require(first["role"] == "developer", "Missing leading developer instructions")
    blocks = first["content"]
    _require(
        isinstance(blocks, list)
        and len(blocks) == 2
        and blocks[0].get("prompt_cache_breakpoint") == {"mode": "explicit"}
        and "prompt_cache_breakpoint" not in blocks[1],
        "Expected a single breakpoint before the fresh context",
    )
    _require(
        history == [{"type": "message", "role": "user", "content": _CACHE_QUESTION}],
        "Request did not contain the expected fresh conversation and question",
    )
    stable, suffix = (block["text"] for block in blocks)
    _require(
        "## Current date and time" not in stable
        and "## Available Devices" not in stable,
        "Live context was included before the breakpoint",
    )
    timestamps = re.findall(r"(?m)^## Current date and time\n([^\n]+)", suffix)
    _require(len(timestamps) == 1, "Missing or duplicate outbound timestamp")
    lights = re.findall(r"(?m)^(light\.[^,\n]+),[^,\n]*,(on|off),", suffix)
    _require(
        len(lights) == len(expected_lights) and dict(lights) == expected_lights,
        "Outbound light snapshot did not match Home Assistant",
    )
    return json.dumps({**first, "content": blocks[:1]}), datetime.fromisoformat(
        timestamps[0]
    )


async def _journey_prompt_cache(
    hass: Any, trace: CacheProviderTrace, user_id: str
) -> None:
    def set_second_light(state: str) -> None:
        current = hass.states.get(_SECOND_LIGHT)
        hass.states.async_set(_SECOND_LIGHT, state, current.attributes)

    async def ask(number: int, expected_lights: dict[str, str]) -> tuple[str, datetime]:
        _require(
            {entity_id: hass.states.get(entity_id).state for entity_id in _LIGHTS}
            == expected_lights,
            "Home Assistant fixture lights have incorrect states",
        )
        speech = await _converse(hass, trace, user_id, _CACHE_QUESTION)
        _require(
            len(trace.requests) == number and not trace.dispatches,
            "Expected one provider request per fresh conversation",
        )
        _require(
            speech.strip().rstrip(".") == str(number), "Incorrect answer to light count"
        )
        counts = trace.usage.get(number, {})
        _require(
            set(counts) == {"input_tokens", "cached_tokens", "cache_write_tokens"}
            and counts["input_tokens"] > 0
            and counts["cached_tokens"] >= 0
            and counts["cache_write_tokens"] >= 0,
            "Missing or invalid terminal provider cache usage",
        )
        if number == 1:
            _require(
                counts["cached_tokens"] == 0 and counts["cache_write_tokens"] > 0,
                "Request A did not produce a cold cache write",
            )
        else:
            _require(counts["cached_tokens"] > 0, "Request B did not read the cache")
        return _cache_snapshot(trace.requests[-1], expected_lights)

    set_second_light("off")
    prefix_a, timestamp_a = await ask(1, _LIGHTS)
    set_second_light("on")
    # The production renderer truncates to seconds. A has already completed.
    await asyncio.sleep(1.1)
    prefix_b, timestamp_b = await ask(2, {**_LIGHTS, _SECOND_LIGHT: "on"})
    first, second = trace.requests
    _require(prefix_a == prefix_b, "Cache prefix changed between requests")
    _require(timestamp_b > timestamp_a, "Outbound timestamp did not advance")
    _require(
        json.dumps({key: value for key, value in first.items() if key != "input"})
        == json.dumps({key: value for key, value in second.items() if key != "input"}),
        "Model settings, ordered tools or cache key changed between requests",
    )


async def _run_journey(
    hass: Any, agent: Any, journey: Any, *args: Any, cache_entry: Any = None
) -> dict[str, Any]:
    started = monotonic()
    provider_calls = 0
    for attempt in (1, 2):
        if cache_entry is not None:
            agent, _ = await _configure_agent(
                hass, cache_entry, cache_namespace=uuid4().hex
            )
            trace = CacheProviderTrace(agent)
        else:
            trace = ProviderTrace(agent)
        try:
            with trace.installed():
                await asyncio.wait_for(
                    journey(hass, trace, *args), timeout=_JOURNEY_TIMEOUT
                )
        except Exception as error:
            if trace.provider_issue:
                status, detail = "inconclusive", trace.provider_issue
            elif isinstance(error, JourneyFailure):
                status, detail = "failed", str(error)
                if (
                    trace.failure_type
                    and detail == "Home Assistant conversation returned an error"
                ):
                    detail += f" ({trace.failure_type})"
            else:
                status, detail = "failed", type(error).__name__
        else:
            status, detail = "success", None
        if trace.tool_failed:
            status, detail = "failed", "Local Function Tool execution failed"
        provider_calls += len(trace.requests)
        # Each attempt uses a new conversation and read-only tools. A dispatch
        # can still expose an app failure, so preserve any failure after one.
        if (
            status == "inconclusive"
            and attempt == 1
            and not trace.dispatches
            and detail != "insufficient_quota"
        ):
            await asyncio.sleep(3)
            continue
        outcome = {
            "status": status,
            "detail": detail,
            "attempts": attempt,
            "provider_calls": provider_calls,
            "duration_ms": round((monotonic() - started) * 1000),
        }
        if cache_entry is not None:
            outcome["cache_usage"] = {
                label: trace.usage.get(number, {})
                for number, label in enumerate(("A", "B"), start=1)
            }
        return outcome


async def _child_main() -> dict[str, Any]:
    from homeassistant import bootstrap, runner
    from homeassistant.helpers import recorder as recorder_helper

    report: dict[str, Any] = {
        "schema": LIVE_OPENAI_SCHEMA,
        "checkout_sha": os.environ[_SHA_ENV],
        "model": os.environ[_MODEL_ENV],
        "api_mode": "responses",
        "homeassistant_version": version("homeassistant"),
        "openai_sdk_version": version("openai"),
        "status": "failed",
        "journeys": {},
    }
    config_dir = Path(os.environ[_CONFIG_DIR_ENV]).resolve()
    sys.path.insert(0, str(config_dir))
    started = monotonic()
    try:
        hass = await bootstrap.async_setup_hass(
            runner.RuntimeConfig(config_dir=str(config_dir), skip_pip=True)
        )
        _require(hass is not None, "Home Assistant boot failed")
        if recorder_helper.DATA_RECORDER not in hass.data:
            recorder_helper.async_initialize_recorder(hass)
        await hass.async_start()
        try:
            entry = await _create_entry(hass)
            if os.environ.get(_PROFILE_ENV) == "hosted-tool-search":
                # The child is normally launched by filename. Share its runner
                # helpers and safe diagnostic type with the benchmark module.
                sys.modules["tests_real_ha.test_live_openai_full_e2e"] = sys.modules[
                    __name__
                ]
                from tests_real_ha.hosted_tool_search_benchmark import run_benchmark

                await run_benchmark(hass, entry, config_dir, report)
                return report
            camera_turn = os.environ.get(_PROFILE_ENV) == _CAMERA_PROFILE
            agent, effort = await _configure_agent(hass, entry, camera_turn=camera_turn)
            _require(
                Path(inspect.getfile(type(agent)))
                .resolve()
                .is_relative_to(config_dir / "custom_components" / DOMAIN),
                "Home Assistant did not load the archived candidate component",
            )
            report["reasoning_effort"] = effort
            if camera_turn:
                report["journeys"] = await _camera_journeys(hass, agent)
                report["status"] = (
                    "success"
                    if all(
                        journey["status"] == "success"
                        for journey in report["journeys"].values()
                    )
                    else "failed"
                )
                return report
            user_id, marker, source_id = await _seed_journeys(hass, agent)
            journeys = {
                "device_state": (_journey_device, (user_id,)),
                "function_tool": (_journey_tool_continuation, (user_id,)),
                "persistent_memory": (_journey_memory, (user_id, marker)),
                "knowledge_library": (_journey_knowledge, (user_id, source_id)),
                "hosted_web_search": (_journey_web_search, (user_id,)),
            }
            for name in live_openai_journeys(os.environ.get(_PROFILE_ENV, "standard")):
                if name == CACHE_JOURNEY:
                    report["journeys"][name] = await _run_journey(
                        hass, agent, _journey_prompt_cache, user_id, cache_entry=entry
                    )
                else:
                    journey, args = journeys[name]
                    report["journeys"][name] = await _run_journey(
                        hass, agent, journey, *args
                    )
        finally:
            await hass.async_stop()
        outcomes = {journey["status"] for journey in report["journeys"].values()}
        report["status"] = (
            "failed"
            if "failed" in outcomes
            else "inconclusive"
            if "inconclusive" in outcomes
            else "success"
        )
    except Exception as error:
        report["detail"] = (
            str(error) if isinstance(error, JourneyFailure) else type(error).__name__
        )
    report["duration_ms"] = round((monotonic() - started) * 1000)
    return report


def _write_configuration(config_dir: Path) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    (config_dir / "configuration.yaml").write_text(
        "homeassistant:\n  name: Live OpenAI End-to-End\n"
        f"http:\n  server_host: 127.0.0.1\n  server_port: {port}\n"
        "recorder:\n"
        + (
            "camera:\nstream:\n"
            if os.environ.get(_PROFILE_ENV) == _CAMERA_PROFILE
            else ""
        ),
        encoding="utf-8",
    )


def test_full_live_openai_eoai_journey(tmp_path: Path) -> None:
    """Boot Home Assistant with the tracked payload from the candidate commit."""
    repo_root = Path(__file__).resolve().parents[1]
    sha = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo_root, text=True
    ).strip()
    assert sha == os.environ.get("GITHUB_SHA", sha)
    config_dir = tmp_path / "ha-config"
    config_dir.mkdir()
    archive = tmp_path / "candidate.tar"
    subprocess.run(
        [
            "git",
            "archive",
            "--format=tar",
            f"--output={archive}",
            sha,
            f"custom_components/{DOMAIN}",
        ],
        cwd=repo_root,
        check=True,
        timeout=60,
    )
    with tarfile.open(archive) as payload:
        payload.extractall(config_dir, filter="data")
    _write_configuration(config_dir)
    report_path = tmp_path / LIVE_OPENAI_REPORT
    env = {
        **os.environ,
        _CHILD_ENV: "1",
        _CONFIG_DIR_ENV: str(config_dir),
        _REPORT_ENV: str(report_path),
        _SHA_ENV: sha,
        "PYTHONPATH": os.pathsep.join([str(config_dir), str(repo_root)]),
    }
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve())],
        cwd=config_dir,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=_CHILD_TIMEOUT,
        check=False,
    )
    assert result.returncode == 0 and report_path.is_file(), (
        "Live HA process produced no report"
    )
    final_report = Path(os.environ.get(_REPORT_ENV, str(report_path)))
    if final_report.resolve() != report_path.resolve():
        final_report.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(report_path, final_report)
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "success", json.dumps(report, sort_keys=True)


if __name__ == "__main__" and os.environ.get(_CHILD_ENV):
    report = asyncio.run(_child_main())
    Path(os.environ[_REPORT_ENV]).write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
