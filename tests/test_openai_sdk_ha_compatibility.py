"""SDK compatibility with Home Assistant's shared legacy HTTPX transport."""

import asyncio
import json
import logging
from pathlib import Path
import re
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
from packaging.requirements import Requirement
import pytest

from custom_components.extended_openai_conversation_responses import helpers
from custom_components.extended_openai_conversation_responses.debug import (
    DebugOpenAIClientProxy,
)


async def test_provider_transport_logs_do_not_expose_credentials_or_mute_other_requests(
    hass, monkeypatch, caplog,
):
    reached_provider = asyncio.Event()
    continue_provider = asyncio.Event()
    captured_requests = []
    secret = "private-connection-token"

    async def respond(request):
        captured_requests.append(request)
        if request.url.host == "provider.invalid":
            reached_provider.set()
            await continue_provider.wait()
            return httpx.Response(200, json={"object": "list", "data": []})
        return httpx.Response(200)

    with caplog.at_level(logging.DEBUG):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as shared:
            monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
            task = asyncio.create_task(helpers.get_authenticated_client(
                hass, "private-provider-key", f"https://provider.invalid/v1?key={secret}",
                None, None, None,
            ))
            try:
                await asyncio.wait_for(reached_provider.wait(), 5)
                await shared.get("https://unrelated.invalid/routine-log-marker")
            finally:
                continue_provider.set()
                await task

    assert captured_requests[0].url.params["key"] == secret
    assert captured_requests[0].headers["Authorization"] == "Bearer private-provider-key"
    assert "routine-log-marker" in caplog.text
    assert secret not in caplog.text
    assert "private-provider-key" not in caplog.text


@pytest.mark.parametrize("api_provider", ["azure", None])
@pytest.mark.parametrize(
    ("base_url", "api_version", "expected_api_version", "expected"),
    [
        (
            "https://resource.openai.azure.com/openai/v1",
            None,
            None,
            ("/openai/v1/models", "/openai/v1/chat/completions"),
        ),
        (
            "https://resource.services.ai.azure.com/openai/v1/",
            "2024-10-21",
            None,
            ("/openai/v1/models", "/openai/v1/chat/completions"),
        ),
        (
            "https://resource.openai.azure.com/team/openai/v1/",
            None,
            None,
            ("/team/openai/v1/models", "/team/openai/v1/chat/completions"),
        ),
        (
            "https://resource.openai.azure.com",
            "2024-10-21",
            "2024-10-21",
            ("/openai/models", "/openai/deployments/home-model/chat/completions"),
        ),
        (
            "https://resource.openai.azure.com",
            None,
            "2025-04-01-preview",
            ("/openai/models", "/openai/deployments/home-model/chat/completions"),
        ),
    ],
)
async def test_azure_endpoint_routes_authentication_and_requests(
    hass, monkeypatch, api_provider, base_url, api_version, expected_api_version, expected
):
    monkeypatch.setenv("OPENAI_API_VERSION", "2025-04-01-preview")
    requests = []

    def respond(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"object": "list", "data": []})
        return httpx.Response(
            200,
            json={
                "id": "chat-1",
                "model": "home-model",
                "object": "chat.completion",
                "created": 0,
                "choices": [],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        client = await helpers.get_authenticated_client(
            hass, "test-key", base_url, api_version, None, api_provider
        )
        await client.chat.completions.create(model="home-model", messages=[])

    assert tuple(request.url.path for request in requests) == expected
    for request in requests:
        assert request.url.params.get("api-version") == expected_api_version
    assert json.loads(requests[-1].content)["model"] == "home-model"


@pytest.mark.parametrize(
    ("api_provider", "endpoint", "api_version", "model_path", "chat_path"),
    [
        (
            "azure",
            "https://gateway.azure-api.net/team/openai/v1",
            None,
            "/team/openai/v1/models",
            "/team/openai/v1/chat/completions",
        ),
        (
            "azure",
            "https://gateway.azure-api.net/team/openai/",
            "2024-10-21",
            "/team/openai/models",
            "/team/openai/deployments/home-model/chat/completions",
        ),
        (
            "openai",
            "https://gateway.azure-api.net/team/llm/v1",
            None,
            "/team/llm/v1/models",
            "/team/llm/v1/chat/completions",
        ),
        (
            "openai",
            "https://api.openai.com/v1",
            None,
            "/v1/models",
            "/v1/chat/completions",
        ),
    ],
)
async def test_endpoint_queries_are_sent_separately_from_the_resource_path(
    hass, monkeypatch, api_provider, endpoint, api_version, model_path, chat_path
):
    requests = []

    def respond(request):
        requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"object": "list", "data": []})
        return httpx.Response(
            200,
            json={"object": "chat.completion", "id": "chat-1", "choices": []},
        )

    configured = f"{endpoint}?tenant=kitchen%2Blab&region=west"
    # Exercise normalization of the SDK environment default as well as the
    # endpoint written by setup or a private backup.
    if endpoint == "https://api.openai.com/v1":
        monkeypatch.setenv("OPENAI_BASE_URL", configured)
        configured = None
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        client = await helpers.get_authenticated_client(
            hass, "test-key", configured, api_version, None, api_provider
        )
        assert not helpers.is_native_openai_connection(
            {"base_url": configured, "api_provider": api_provider}, client=client
        )
        await client.chat.completions.create(model="home-model", messages=[])

    assert [request.url.path for request in requests] == [model_path, chat_path]
    for request in requests:
        assert request.url.params.get("tenant") == "kitchen+lab"
        assert request.url.params.get("region") == "west"
        assert request.url.params.get("api-version") == api_version


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("tenant=one&tenant=two", "unique names"),
        ("tenant=", "unique names"),
        ("=value", "unique names"),
        ("tenant=%FF", "UTF-8"),
    ],
)
def test_endpoint_rejects_query_parameters_the_sdk_cannot_preserve(query, message):
    with pytest.raises(helpers.ProviderEndpointError, match=message):
        helpers.resolve_provider_endpoint(
            "azure", f"https://gateway.azure-api.net/openai/v1/?{query}", None
        )


@pytest.mark.parametrize(
    ("api_version", "environment_version"), [(None, None), ("", "2024-10-21")]
)
def test_legacy_azure_requires_an_effective_api_version(
    monkeypatch, api_version, environment_version
):
    if environment_version is None:
        monkeypatch.delenv("OPENAI_API_VERSION", raising=False)
    else:
        monkeypatch.setenv("OPENAI_API_VERSION", environment_version)

    with pytest.raises(helpers.ProviderEndpointError, match=r"requires.*api_version"):
        helpers.resolve_provider_endpoint(
            None, "https://resource.openai.azure.com", api_version
        )


@pytest.mark.parametrize("provider", ["openai", "azure"])
@pytest.mark.parametrize("skip_authentication", [False, True])
async def test_sdk_resources_prepared_off_loop_before_debug_wrapper(
    monkeypatch, provider, skip_authentication
):
    """Use real cached SDK resources and transport, with a genuine worker thread."""
    from openai import AsyncOpenAI
    from openai.resources.chat import AsyncChat

    loop_thread = get_ident()
    initialized = []
    requests = []

    def observe(cls, name):
        descriptor = vars(cls)[name]

        def get(instance):
            if name not in vars(instance):
                initialized.append((name, get_ident()))
            return descriptor.__get__(instance, type(instance))

        monkeypatch.setattr(cls, name, property(get))

    for name in ("responses", "chat", "embeddings", "models"):
        observe(AsyncOpenAI, name)
    observe(AsyncChat, "completions")

    async def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"object": "list", "data": []})

    async def executor(function, *args):
        return await asyncio.to_thread(function, *args)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        client = await helpers.get_authenticated_client(
            SimpleNamespace(async_add_executor_job=executor),
            "test-key",
            "https://mock.invalid/v1",
            "2024-10-21" if provider == "azure" else None,
            "test-org",
            provider,
            skip_authentication=skip_authentication,
        )
        assert [name for name, _ in initialized] == [
            "responses", "chat", "completions", "embeddings", "models"
        ]
        assert all(thread != loop_thread for _, thread in initialized)
        before_wrapper = list(initialized)
        wrapped = DebugOpenAIClientProxy(client)
        assert initialized == before_wrapper
        assert wrapped.responses._delegate is client.responses
        assert wrapped.chat.completions._delegate is client.chat.completions
        assert wrapped.embeddings._delegate is client.embeddings
        assert client._client is shared
        assert not shared.is_closed
        assert len(requests) == (0 if skip_authentication else 1)


@pytest.mark.parametrize("stage", ["constructor", "headers", "resources"])
@pytest.mark.parametrize("skip_authentication", [False, True])
async def test_required_sdk_initialization_errors_propagate(
    monkeypatch, stage, skip_authentication
):
    """Required initialization is not an optional warm-up failure."""
    from openai import AsyncOpenAI, OpenAIError

    error = OpenAIError("initialization failed")
    optional_warmup = Mock()
    monkeypatch.setattr(helpers, "_warm_response_stream_adapter", optional_warmup)

    def fail(*_args, **_kwargs):
        raise error

    if stage == "constructor":
        monkeypatch.setattr(helpers, "AsyncOpenAI", fail)
    elif stage == "headers":
        monkeypatch.setattr(AsyncOpenAI, "platform_headers", fail)
    else:
        monkeypatch.setattr(AsyncOpenAI, "responses", property(fail))

    async def executor(function, *args):
        return await asyncio.to_thread(function, *args)

    async with httpx.AsyncClient() as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        with pytest.raises(OpenAIError) as caught:
            await helpers.get_authenticated_client(
                SimpleNamespace(async_add_executor_job=executor),
                "test-key", None, None, None, "openai",
                skip_authentication=skip_authentication,
            )
        assert caught.value is error
        assert not shared.is_closed
        optional_warmup.assert_not_called()


def test_tagged_stream_warmup_selects_only_cached_supported_factories(monkeypatch):
    """Cover both SDK dispatch paths even when HA pins an older SDK."""
    from functools import lru_cache
    from typing import get_args

    from openai import _models
    from openai.types.responses import ResponseStreamEvent

    union, metadata = get_args(ResponseStreamEvent)
    if not hasattr(metadata, "discriminator"):
        pytest.skip("No SDK discriminator")
    key = (union, metadata.discriminator)
    legacy = Mock()
    tagged = Mock()
    monkeypatch.setattr(_models, "TypeAdapter", lru_cache()(legacy))
    monkeypatch.setattr(_models, "_tagged_adapter", lru_cache()(tagged), raising=False)
    variants = Mock(return_value={"tag": object})
    monkeypatch.setattr(_models, "_tagged_variants", lru_cache()(variants), raising=False)
    helpers._warm_response_stream_adapter()
    variants.assert_called_once_with(*key)
    tagged.assert_called_once_with(*key)
    legacy.assert_not_called()

    # An unindexable union still takes the legacy validation path.
    monkeypatch.setattr(_models, "_tagged_variants", lru_cache()(lambda *_: {}))
    helpers._warm_response_stream_adapter()
    legacy.assert_called_once_with(union)


async def test_stream_adapter_warmup_reuses_real_stream_validator(monkeypatch):
    """The exact cache used by real SSE decoding is filled on the worker."""
    from typing import get_args

    from openai import _models
    from openai.types.responses import ResponseStreamEvent, ResponseTextDeltaEvent
    from pydantic import ValidationError

    from tests.test_openai_sdk_wire import _close_client

    tagged = hasattr(_models, "_tagged_adapter") and hasattr(_models, "_tagged_variants")
    factory_name = "_tagged_adapter" if tagged else "TypeAdapter"
    factory = getattr(_models, factory_name)
    if tagged:
        _models._tagged_variants.cache_clear()
    if not callable(getattr(factory, "cache_info", None)):
        pytest.skip("SDK does not cache validation adapters; optimization is skipped")
    factory.cache_clear()
    threads = []

    def tracked_factory(*args):
        threads.append(get_ident())
        return factory(*args)

    tracked_factory.cache_info = factory.cache_info
    monkeypatch.setattr(_models, factory_name, tracked_factory)
    loop_thread = get_ident()
    event = {
        "type": "response.output_text.delta", "delta": "Hello",
        "item_id": "msg_test", "content_index": 0, "output_index": 0,
        "sequence_number": 0, "logprobs": [],
    }
    requests = []
    nested = {
        "type": "response.output_item.added", "output_index": 0, "sequence_number": 1,
        "item": {"id": "msg_test", "type": "message", "role": "assistant",
                 "content": [], "status": "in_progress"},
    }
    payload = "".join(f"data: {json.dumps(item)}\n\n" for item in (event, nested))

    async def respond(request):
        requests.append(request)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            content=f"{payload}data: [DONE]\n\n".encode(),
        )

    async def executor(function, *args):
        return await asyncio.to_thread(function, *args)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        client = await helpers.get_authenticated_client(
            SimpleNamespace(async_add_executor_job=executor),
            "test-key", "https://mock.invalid/v1", None, None, "openai",
            skip_authentication=True,
        )
        assert not requests
        assert threads and all(thread != loop_thread for thread in threads)
        warmed = factory.cache_info()
        assert warmed.misses == 1 and warmed.currsize == 1
        # construct_type unwraps the Annotated event union before validation.
        union, metadata = get_args(ResponseStreamEvent)
        if tagged:
            variants = _models._tagged_variants.cache_info()
            assert variants.misses == 1 and variants.currsize == 1
            adapter = factory(union, metadata.discriminator)
        else:
            adapter = factory(union)
        assert factory.cache_info().misses == warmed.misses
        with pytest.raises(ValidationError):
            adapter.validate_python({"type": "response.output_text.delta"})
        for _ in range(2):
            stream = await client.responses.create(model="gpt-test", input="Hi", stream=True)
            async with stream:
                events = [item async for item in stream]
            assert len(events) == 2
            assert isinstance(events[0], ResponseTextDeltaEvent)
            assert events[0].delta == "Hello"
            assert events[1].item.id == "msg_test"
        assert len(requests) == 2
        assert factory.cache_info().misses == warmed.misses
        assert factory.cache_info().hits >= warmed.hits + 3
        if tagged:
            used = _models._tagged_variants.cache_info()
            assert used.misses == variants.misses
            assert used.hits >= variants.hits + 4
        assert threads[-1] == loop_thread
        await _close_client(client)


@pytest.mark.parametrize("skip_authentication", [False, True])
@pytest.mark.parametrize("incompatibility", [
    "missing_factory", "missing_event", "uncached_factory", "different_type", "construction_error"
])
async def test_optional_adapter_incompatibility_does_not_break_setup(
    monkeypatch, caplog, skip_authentication, incompatibility
):
    from openai import _models
    from openai.types import responses

    from tests.test_openai_sdk_wire import _close_client

    factory = Mock(side_effect=RuntimeError("optional optimization failed"))
    if incompatibility != "uncached_factory":
        factory.cache_info = lambda: None
    else:
        # Mock auto-attributes would otherwise look like an SDK cache.
        def uncached_factory(*_args):
            pytest.fail("uncached factory should be skipped")

        factory = uncached_factory

    requests = []

    async def respond(request):
        requests.append(request)
        if request.url.path.endswith("/responses"):
            event = {
                "type": "response.output_text.delta", "delta": "Still streaming",
                "item_id": "msg_test", "content_index": 0, "output_index": 0,
                "sequence_number": 0, "logprobs": [],
            }
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n".encode(),
            )
        return httpx.Response(200, json={"object": "list", "data": []})

    async def executor(function, *args):
        return await asyncio.to_thread(function, *args)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        with monkeypatch.context() as internals:
            # Exercise the original union factory even on tagged SDK releases.
            internals.delattr(_models, "_tagged_adapter", raising=False)
            if incompatibility == "missing_factory":
                internals.delattr(_models, "TypeAdapter")
            elif incompatibility == "missing_event":
                internals.delattr(responses, "ResponseStreamEvent")
            elif incompatibility == "different_type":
                internals.setattr(responses, "ResponseStreamEvent", int)
            else:
                internals.setattr(_models, "TypeAdapter", factory)
            client = await helpers.get_authenticated_client(
                SimpleNamespace(async_add_executor_job=executor),
                "test-key", "https://mock.invalid/v1", None, None, "openai",
                skip_authentication=skip_authentication,
            )
        assert client._client is shared and not shared.is_closed
        assert len(requests) == (0 if skip_authentication else 1)
        assert not [record for record in caplog.records if record.levelno >= 30]
        if incompatibility == "construction_error":
            factory.assert_called_once()
        stream = await client.responses.create(model="gpt-test", input="Hi", stream=True)
        async with stream:
            events = [item async for item in stream]
        assert len(events) == 1 and events[0].delta == "Still streaming"
        assert len(requests) == (1 if skip_authentication else 2)
        await _close_client(client)


@pytest.mark.parametrize("sdk", ["2.21.0", "2.45.0", "3.10.0", "3.26.0", "3.60.0"])
def test_manifest_allows_supported_ha_pins_and_future_3x_but_excludes_4(sdk):
    manifest = json.loads(
        (
            Path(__file__).parents[1]
            / "custom_components/extended_openai_conversation_responses/manifest.json"
        ).read_text()
    )
    requirement = next(
        Requirement(value)
        for value in manifest["requirements"]
        if Requirement(value).name == "openai"
    )
    assert requirement.specifier.contains(sdk)
    assert not requirement.specifier.contains("2.20.0")
    assert requirement.specifier.contains("3.60.1")
    assert requirement.specifier.contains("3.99.0")
    assert not requirement.specifier.contains("4.0.0")


def test_sdk_matrix_selects_compatible_ha_snapshots_and_enforces_constraints():
    import yaml

    path = Path(__file__).parents[1] / ".github/workflows/openai-sdk-compatibility.yml"
    job = yaml.safe_load(path.read_text())["jobs"]["sdk-contract"]
    matrix = job["strategy"]["matrix"]["include"]
    selections = [json.loads(value) for value in re.findall(r"'(\[.*?\])'", matrix)]
    assert len(selections) == 2
    extended, minimal = selections
    assert minimal == [{"sdk": "2.21.0", "ha": "2026.7.0"}]
    pairs = {row["sdk"]: row["ha"] for row in extended}
    assert pairs == {"2.21.0": "2026.7.0", "2.45.0": "2026.8.0", "3.10.0": "2026.10.0", "3.26.0": "2026.11.3"}
    installs = [step.get("run", "") for step in job["steps"] if "pip install --constraint" in step.get("run", "")]
    assert len(installs) == 1
    assert '--constraint "$CONSTRAINTS" "openai==$EXPECTED_SDK"' in installs[0]
    assert "package_constraints.txt" in installs[0]
    preparation = next(step["run"] for step in job["steps"] if "EOAI_TEST_REQUIREMENTS" in step.get("run", ""))
    assert 'python -m venv "$RUNNER_TEMP/sdk-venv"' in preparation
    assert 'bash ci/reconcile_stable_environment.sh' in preparation


@pytest.mark.parametrize("provider", ["openai", "azure"])
async def test_real_sdk_authentication_uses_ha_transport_once(
    hass, monkeypatch, provider
):
    requests = []

    async def models(request):
        requests.append(request)
        return httpx.Response(
            200,
            request=request,
            json={
                "object": "list",
                "data": [
                    {
                        "id": "gpt-test",
                        "object": "model",
                        "created": 0,
                        "owned_by": "test",
                    }
                ],
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(models)
    ) as shared_client:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared_client)
        client = await helpers.get_authenticated_client(
            hass,
            "test-key",
            "https://mock.invalid/v1",
            "2024-10-21" if provider == "azure" else None,
            None,
            provider,
        )
        assert client._client is shared_client
        assert len(requests) == 1
        if provider == "azure":
            assert requests[0].url.path == "/v1/openai/models"
            assert requests[0].url.params["api-version"] == "2024-10-21"
            assert requests[0].headers["api-key"] == "test-key"
        else:
            assert requests[0].url.path == "/v1/models"
            assert requests[0].headers["authorization"] == "Bearer test-key"


@pytest.mark.parametrize("gazetteer", [False, True])
@pytest.mark.parametrize("sdk", ["2.21.0", "2.45.0", "3.10.0", "3.26.0"])
def test_ci_dependency_install_respects_selected_ha_constraints(
    tmp_path, monkeypatch, sdk, gazetteer
):
    from ci import install_ha_dependencies

    ha_package = tmp_path / "homeassistant"
    (ha_package / "components" / "conversation").mkdir(parents=True)
    constraints = ha_package / "package_constraints.txt"
    constraints.write_text(
        f"openai=={sdk}\nvoluptuous-openapi==0.2.0\npydantic==2.13.5\n"
    )
    (ha_package / "components" / "conversation" / "manifest.json").write_text(json.dumps({"requirements": ["gazetteer-matcher==1.1.0"] if gazetteer else []}))
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "requirements": [
                    "openai>=2.21.0,<=3.26.0",
                    "voluptuous-openapi==0.4.1",
                ],
                "dependencies": ["conversation"],
            }
        )
    )
    previous_manifest = tmp_path / "previous.json"
    previous_manifest.write_text(json.dumps({"requirements": ["legacy-dependency==1"]}))
    infrared = ha_package / "components" / "infrared"
    infrared.mkdir()
    (infrared / "manifest.json").write_text(json.dumps({"requirements": ["ir-dependency==1"]}))
    monkeypatch.setattr(
        install_ha_dependencies.homeassistant, "__path__", [str(ha_package)]
    )
    monkeypatch.setattr(
        install_ha_dependencies.sys,
        "argv",
        ["install_ha_dependencies.py", "--manifest", str(manifest),
         "--manifest", str(previous_manifest), "--integration", "infrared"],
    )
    commands = []
    captured_constraints = []
    monkeypatch.setattr(
        install_ha_dependencies,
        "requires",
        lambda _name: [
            "pydantic==2.13.5",
            "aiohttp[speedups]>=3.9",
            "voluptuous-openapi==0.2.0",
            "unavailable==1; extra == 'unused'",
        ],
    )

    def capture(command):
        commands.append(command)
        captured_constraints.append(
            Path(command[command.index("--constraint") + 1]).read_text()
        )

    monkeypatch.setattr(install_ha_dependencies.subprocess, "check_call", capture)
    install_ha_dependencies.main()
    assert len(commands) == 1
    command = commands[0]
    assert captured_constraints == [
        f"pydantic==2.13.5\naiohttp>=3.9\nvoluptuous-openapi==0.2.0\nopenai=={sdk}\nvoluptuous-openapi==0.2.0\npydantic==2.13.5\n"
    ]
    assert ("gazetteer-matcher==1.1.0" in command) == gazetteer
    assert "voluptuous-openapi==0.4.1" in command
    assert "openai>=2.21.0,<=3.26.0" in command
    assert "legacy-dependency==1" in command
    assert "ir-dependency==1" in command


@pytest.mark.parametrize("provider", ["openai", "azure"])
@pytest.mark.parametrize(
    ("code", "guidance"),
    [
        ("invalid_api_key", "rejected the new API key"),
        ("rate_limit_exceeded", "Try again later"),
        ("insufficient_quota", "billing"),
    ],
)
async def test_successful_http_status_cannot_validate_an_explicitly_rejected_key(
    hass, monkeypatch, provider, code, guidance
):
    """The SDK accepts a 200 error object as an empty page on both routes."""
    from homeassistant.config_entries import ConfigEntryState
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.extended_openai_conversation_responses.provider_credentials import (
        async_replace_api_key,
    )

    entry = SimpleNamespace(
        entry_id="account",
        state=ConfigEntryState.LOADED,
        disabled_by=None,
        data={
            "api_provider": provider,
            "base_url": "https://provider.invalid/v1",
            "api_version": "2024-10-21" if provider == "azure" else None,
            "api_key": "existing",
        },
    )
    hass.config_entries.async_get_entry.return_value = entry
    requests = []

    def reply(request):
        requests.append(request)
        return httpx.Response(200, json=(
            {"error": {"code": code, "message": "private provider detail"}}
            if len(requests) == 1
            else {"object": "list", "data": []}
        ))

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        with pytest.raises(HomeAssistantError) as caught:
            await async_replace_api_key(hass, entry, "candidate")
        assert guidance in str(caught.value)
        assert "private provider detail" not in str(caught.value)
        assert len(requests) == 1
        hass.config_entries.async_update_entry.assert_not_called()
        hass.config_entries.async_schedule_reload.assert_not_called()
        assert entry.data["api_key"] == "existing"

        # A genuine empty list is a valid response to the connection probe.
        hass.config_entries.async_update_entry.return_value = True
        result = await async_replace_api_key(hass, entry, "another")
        assert result["validation_performed"] is True
        hass.config_entries.async_update_entry.assert_called_once()
        assert len(requests) == 2


@pytest.mark.parametrize("code", ["invalid_api_key", "rate_limit_exceeded", "insufficient_quota"])
async def test_existing_connection_handles_a_model_list_error_inside_http_200(
    hass, monkeypatch, code
):
    from custom_components.extended_openai_conversation_responses.provider_errors import (
        ProviderStreamError,
        classify_config_provider_error,
    )

    def reply(request):
        return httpx.Response(200, json={"error": {"code": code, "message": "private"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as shared:
        monkeypatch.setattr(helpers, "get_async_client", lambda _hass: shared)
        startup = helpers.get_authenticated_client(
            hass, "key", "https://provider.invalid/v1", None, None, "openai",
            allow_transient_probe_failure=True,
        )
        if code == "invalid_api_key":
            with pytest.raises(ProviderStreamError) as caught:
                await startup
            assert classify_config_provider_error(caught.value) == "invalid_auth"
        else:
            assert (await startup)._client is shared
