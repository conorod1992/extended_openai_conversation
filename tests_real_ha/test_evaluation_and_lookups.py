"""HA evaluation and explicit read-only service grants through public boundaries."""

from copy import deepcopy
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, MockUser
import yaml

from custom_components.extended_openai_conversation_responses.agent_config import (
    validate_function_tools,
)
from custom_components.extended_openai_conversation_responses.const import API_MODE_AUTO
from custom_components.extended_openai_conversation_responses.native_action_plan import (
    async_prepare_native_plan,
    require_current_action,
)
from homeassistant.components import ai_task
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
from homeassistant.core import Context, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from tests_real_ha.test_ai_task_provider_wire import _task_entity, _wire
from tests_real_ha.test_prepared_effect_recovery import exchange_owner


def documented_yaml(path, section):
    text = (Path(__file__).parents[1] / "docs" / path).read_text(encoding="utf-8")
    return text.split(section, 1)[1].split("```yaml", 1)[1].split("```", 1)[0]


async def test_documented_lookup(hass):
    args, _, calls, context = lookup_fixture(hass)
    example = documented_yaml(
        "functions/native-details.md", "## Read prices or recipes"
    )
    tool = yaml.safe_load(
        example.replace(
            "REPLACE_WITH_ENTRY_ID", args["service_data"]["config_entry_id"]
        )
    )
    validate_function_tools([tool])
    owner, log, exchange = exchange_owner(
        hass,
        tool["function"],
        SimpleNamespace(context=context, device_id=None),
        parameters=tool["spec"]["parameters"],
    )
    owner._effective_guest_policy = lambda: SimpleNamespace(guest_active=False)
    args["service_data"].update(search_terms="soup", result_limit=3)
    await exchange(args)
    assert len(calls) == 1, log.content[-1]
    assert calls[0].data["search_terms"] == "soup"


async def test_evaluate_service_example(hass, monkeypatch):
    if not hasattr(ai_task, "async_evaluate"):
        pytest.skip("This HA release predates evaluation")
    entry, entity_id = await _task_entity(hass, API_MODE_AUTO, chat_model="gpt-6-luna")
    if not hasattr(entry.runtime_data, "decisions"):
        pytest.skip("This HA release pins an SDK without Decisions")
    _wire(
        monkeypatch,
        entry,
        [
            (
                200,
                {
                    "model": "gpt-6-luna",
                    "answers": [
                        {"name": "delivered", "type": "predicate", "probability": 0.95}
                    ],
                },
            )
        ],
    )
    (example,) = yaml.safe_load(
        documented_yaml("features/ai-task.md", "## Evaluate state")
    )
    domain, service = example["action"].split(".")
    result = await hass.services.async_call(
        domain,
        service,
        {**example["data"], "entity_id": entity_id},
        blocking=True,
        return_response=True,
    )
    assert result["answers"]["delivered"]["noul"] == 0.95


@pytest.mark.parametrize("change_settings", [False, True])
async def test_rename_during_evaluation(hass, monkeypatch, change_settings):
    """Only a cosmetic edit may preserve an in-flight decision."""
    if not hasattr(ai_task, "async_evaluate"):
        pytest.skip("This HA release predates evaluation")
    entry, entity_id = await _task_entity(hass, API_MODE_AUTO, chat_model="gpt-6-luna")
    client = entry.runtime_data
    if not hasattr(client, "decisions"):
        pytest.skip("This HA release pins an SDK without Decisions")
    sub = next(iter(entry.subentries.values()))

    async def decide(**kwargs):
        data = dict(sub.data)
        if change_settings:
            data["chat_model"] = "gpt-5.6"
        assert hass.config_entries.async_update_subentry(
            entry, sub, title="Forecast", data=data
        )
        answer = SimpleNamespace(type="predicate", name="wet", probability=0.8)
        return SimpleNamespace(answers=[answer])

    monkeypatch.setattr(client.decisions, "create", decide)
    pending = ai_task.async_evaluate(
        hass,
        entity_id=entity_id,
        task_name="Forecast",
        state="rain",
        questions={"wet": {"type": "noul", "instructions": "Wet?"}},
    )
    if change_settings:
        with pytest.raises(HomeAssistantError):
            await pending
    else:
        result = await pending
        assert result.as_dict()["answers"]["wet"]["noul"] == 0.8
    await hass.async_block_till_done()
    assert (entry.runtime_data is client) == (not change_settings)
    device = next(
        row
        for row in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if (entry.domain, sub.subentry_id) in row.identifiers
    )
    assert device.name == "Forecast"


async def test_rename_unregistered_task_keeps_sibling_client(hass):
    from custom_components.extended_openai_conversation_responses.live_subentry_updates import (
        is_live_subentry_update,
        track_task_titles,
    )
    from tests_real_ha.test_ai_task_runtime import _entry

    entry = _entry()
    entry.add_to_hass(hass)
    second = ConfigSubentry(
        subentry_type="ai_task_data", title="Other", data={}, unique_id=None
    )
    hass.config_entries.async_add_subentry(entry, second)
    observed = []

    async def listen(hass, current):
        observed.append(is_live_subentry_update())

    callback = track_task_titles(entry, listen)
    hass.config_entries.async_update_subentry(entry, second, title="Other renamed")
    await callback(hass, entry)
    hass.config_entries.async_update_entry(entry, options={"changed": True})
    hass.config_entries.async_update_subentry(entry, second, title="Again")
    await callback(hass, entry)
    assert observed == [True, False]


async def test_removed_task_cannot_return_an_evaluation(hass):
    """The parent client can outlive an AI Task removed during a provider turn."""
    from custom_components.extended_openai_conversation_responses.ai_task import (
        ExtendedOpenAITaskEntity,
    )
    from tests_real_ha.test_ai_task_runtime import _entry

    if not hasattr(ai_task, "async_evaluate"):
        pytest.skip("This HA release predates evaluation")
    entry = _entry(API_MODE_AUTO)
    entry.add_to_hass(hass)
    sub = next(iter(entry.subentries.values()))
    hass.config_entries.async_update_subentry(
        entry, sub, data={**sub.data, "chat_model": "gpt-6-luna"}
    )

    async def decide(**kwargs):
        hass.config_entries.async_remove_subentry(entry, sub.subentry_id)
        answer = SimpleNamespace(type="predicate", name="wet", probability=0.9)
        return SimpleNamespace(answers=[answer])

    create = AsyncMock(side_effect=decide)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    entry.runtime_data = SimpleNamespace(decisions=SimpleNamespace(create=create))
    entity = ExtendedOpenAITaskEntity(entry, sub)
    entity.hass = hass
    task = SimpleNamespace(
        questions={"wet": {"type": "noul", "instructions": "Is it wet?"}},
        state="rain",
        attachments=None,
    )
    with pytest.raises(HomeAssistantError, match="task.*changed"):
        await entity._async_evaluate(task)
    assert sub.subentry_id not in entry.subentries
    create.assert_awaited_once()


async def test_real_evaluation(hass, monkeypatch, tmp_path):
    if not hasattr(ai_task, "async_evaluate"):
        pytest.skip("This HA release predates evaluation")
    entry, entity_id = await _task_entity(hass, API_MODE_AUTO, chat_model="gpt-6-luna")
    if not hasattr(entry.runtime_data, "decisions"):
        pytest.skip("This HA release pins an SDK without Decisions")
    questions = {
        "wet": {"type": "noul", "instructions": "Is it wet?"},
        "sky": {
            "type": "choice",
            "instructions": "Which sky?",
            "criteria": {"a": "gray", "b": "blue"},
        },
        "wind": {
            "type": "score",
            "instructions": "Wind?",
            "criteria": ["calm", "storm"],
        },
    }
    answers = [
        {
            "type": "score",
            "name": "wind",
            "score": 0.25,
            "confidence": 0.75,
            "probabilities": [
                {"value": 1, "label": "1", "probability": 0.25},
                {"value": 0, "label": "0", "probability": 0.75},
            ],
        },
        {"type": "predicate", "name": "wet", "probability": 0.7},
        {
            "type": "choice",
            "name": "sky",
            "choice": "a",
            "confidence": 0.8,
            "probabilities": [
                {"value": "a", "probability": 0.8},
                {"value": "b", "probability": 0.2},
            ],
        },
    ]
    wire = _wire(
        monkeypatch,
        entry,
        [
            (200, {"answers": answers, "model": "gpt-6-luna"}),
            (200, {"answers": [answers[1]], "model": "gpt-6-luna"}),
        ],
    )
    result = await ai_task.async_evaluate(
        hass,
        entity_id=entity_id,
        task_name="Forecast",
        state={"rain": True},
        questions=questions,
    )
    assert result.as_dict()["answers"] == {
        "wet": {"type": "noul", "noul": 0.7},
        "sky": {"type": "choice", "choice": "a", "probabilities": {"a": 0.8, "b": 0.2}},
        "wind": {"type": "score", "score": 0.25, "probabilities": [0.75, 0.25]},
    }
    assert len(wire.requests) == 1
    request = wire.requests[0]
    assert request["path"] == "/v1/decisions"
    body = request["body"]
    assert set(body) == {"input", "questions", "model"}
    assert body["input"] == '{"rain":true}'
    assert body["model"] == "gpt-6-luna"
    assert body["questions"][0]["type"] == "predicate"
    assert body["questions"][1]["choices"][1] == {"value": "b", "description": "blue"}
    assert body["questions"][2]["levels"][1] == {"label": "1", "description": "storm"}

    (tmp_path / "frame.png").write_bytes(b"frame")
    hass.config.media_dirs["local"] = str(tmp_path)
    image = await ai_task.async_evaluate(
        hass,
        entity_id=entity_id,
        task_name="Image",
        questions={"wet": questions["wet"]},
        attachments=[
            {
                "media_content_id": "media-source://media_source/local/frame.png",
                "media_content_type": "image/png",
            }
        ],
    )
    assert image.answers["wet"].noul == 0.7
    assert wire.requests[1]["body"]["input"] == [
        {
            "role": "user",
            "content": [
                {"type": "input_image", "image_url": "data:image/png;base64,ZnJhbWU="}
            ],
        }
    ]


def lookup_fixture(
    hass, *, domain="mealie", service="get_recipes", support=SupportsResponse.ONLY
):
    entry = MockConfigEntry(domain=domain)
    entry.add_to_hass(hass)
    user = MockUser(id="admin", is_owner=True)
    user.add_to_hass(hass)
    context = Context(user_id=user.id)
    calls = []

    async def lookup(call):
        calls.append(call)
        return {"found": "test-item"}

    lookup.__module__ = f"homeassistant.components.{domain}.services"
    lookup.__name__ = f"_async_{service}"
    handler = lookup
    if domain == "nordpool":

        async def get_prices(operation, call):
            return await operation(call)

        get_prices.__module__ = lookup.__module__
        lookup.__name__ = service
        handler = partial(get_prices, lookup)
    hass.services.async_register(domain, service, handler, supports_response=support)
    key = "config_entry_id" if domain == "mealie" else "config_entry"
    args = {"domain": domain, "service": service, "service_data": {key: entry.entry_id}}
    if domain == "nordpool":
        args["service_data"]["date"] = "2026-12-01"
    if service == "get_recipe":
        args["service_data"]["recipe_id"] = "recipe-1"
    parameters = {
        "type": "object",
        "required": ["domain", "service", "service_data"],
        "properties": {
            "domain": {"type": "string", "enum": [domain]},
            "service": {"type": "string", "enum": [service]},
            "service_data": {
                "type": "object",
                "required": [key],
                "properties": {
                    key: {"type": "string", "enum": [entry.entry_id]},
                    "date": {"type": "string"},
                    "recipe_id": {"type": "string"},
                },
            },
        },
    }
    return args, parameters, calls, context


@pytest.mark.parametrize(
    ("domain", "service", "batch"),
    [
        ("mealie", "get_recipes", False),
        ("mealie", "get_recipe", True),
        ("nordpool", "get_prices_for_date", False),
        ("nordpool", "get_price_indices_for_date", True),
    ],
)
async def test_lookup_exchange(hass, domain, service, batch):
    args, params, calls, context = lookup_fixture(hass, domain=domain, service=service)
    if batch:
        params = {
            "type": "object",
            "properties": {"list": {"type": "array", "items": params}},
            "required": ["list"],
        }
        args = {"list": [args]}
    function = {
        "type": "native",
        "name": "execute_service" if batch else "execute_service_single",
    }
    validate_function_tools(
        [
            {
                "spec": {"name": "lookup", "description": "Read", "parameters": params},
                "function": function,
            }
        ]
    )
    owner, log, exchange = exchange_owner(
        hass,
        function,
        SimpleNamespace(context=context, device_id=None),
        parameters=params,
    )
    owner._effective_guest_policy = lambda: SimpleNamespace(guest_active=False)
    await exchange(args)
    assert len(calls) == 1, log.content[-1]
    assert calls[0].context.user_id == context.user_id
    assert "test-item" in str(log.content[-1])


@pytest.mark.parametrize(
    "case",
    [
        "generic",
        "different_entry",
        "unknown_entry",
        "entity",
        "empty",
        "nested",
        "unsigned",
        "nonadmin",
        "guest",
        "future",
        "unreviewed",
        "optional",
        "mixed",
        "foreign",
        "bad_limit",
        "wrong_handler",
        "missing",
        "bad_recipe",
        "unbound",
    ],
)
async def test_denied_lookups_never_dispatch(hass, case):
    args, params, calls, context = lookup_fixture(
        hass,
        domain="nordpool" if case == "unbound" else "mealie",
        service={"unreviewed": "import_recipe", "bad_recipe": "get_recipe"}.get(
            case, "get_prices_for_date" if case == "unbound" else "get_recipes"
        ),
        support=SupportsResponse.OPTIONAL
        if case == "optional"
        else SupportsResponse.ONLY,
    )
    if case == "generic":
        params = {"type": "object"}
    if case == "unknown_entry":
        params["properties"]["service_data"]["properties"]["config_entry_id"][
            "enum"
        ] = ["other"]
        args["service_data"]["config_entry_id"] = "other"
    if case == "different_entry":
        args["service_data"]["config_entry_id"] = "other"
    if case in {"entity", "empty"}:
        args["service_data"]["entity_id"] = [] if case == "empty" else "light.test"
    if case == "nested":
        args["service_data"]["search_terms"] = {"entity_id": "light.test"}
    if case == "bad_limit":
        args["service_data"]["result_limit"] = 101
    if case == "unsigned":
        context = Context()
    if case == "nonadmin":
        user = MockUser(id="ordinary", is_owner=False, groups=[])
        user.add_to_hass(hass)
        context = Context(user_id=user.id)
    if case == "missing":
        hass.services.async_remove("mealie", "get_recipes")
    if case == "bad_recipe":
        args["service_data"]["recipe_id"] = "../invalid"
    if case in {"foreign", "wrong_handler", "unbound"}:

        async def replacement(call):
            calls.append(call)

        if case != "foreign":
            replacement.__module__ = (
                f"homeassistant.components.{args['domain']}.services"
            )
        hass.services.async_register(
            args["domain"],
            args["service"],
            replacement,
            supports_response=SupportsResponse.ONLY,
        )
    mixed = case == "mixed"
    if mixed:
        args = {"list": [args, deepcopy(args)]}
        params = {
            "type": "object",
            "properties": {"list": {"type": "array", "items": params}},
        }
    with pytest.raises(HomeAssistantError):
        await async_prepare_native_plan(
            hass,
            "execute_service" if mixed else "execute_service_single",
            args,
            context,
            [],
            authored_spec={"parameters": params},
            lookup_policy=lambda: SimpleNamespace(guest_active=case == "guest"),
            fixed_targets=case == "future",
        )
    assert calls == []


@pytest.mark.parametrize("change", ["guest", "inactive", "registration", "entry"])
async def test_lookup_rechecks_before_submission(hass, monkeypatch, change):
    from custom_components.extended_openai_conversation_responses import ha_actions
    from custom_components.extended_openai_conversation_responses.functions.native import (
        NativeFunction,
    )

    args, params, calls, context = lookup_fixture(hass)
    policy = SimpleNamespace(guest_active=False)
    plan = await async_prepare_native_plan(
        hass,
        "execute_service_single",
        args,
        context,
        [],
        authored_spec={"parameters": params},
        lookup_policy=lambda: policy,
    )
    with pytest.raises(HomeAssistantError, match="Invalid lookup target scope"):
        require_current_action(hass, replace(plan.actions[0], fixed_targets=True))
    prepare = ha_actions.prepare_service_dispatch

    async def change_after_preparation(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        if change == "guest":
            policy.guest_active = True
        elif change == "registration":
            hass.services.async_remove("mealie", "get_recipes")
        elif change == "entry":
            monkeypatch.setattr(hass.config_entries, "async_get_entry", lambda _: None)
        else:
            monkeypatch.setattr(
                hass.auth, "async_get_user", AsyncMock(return_value=None)
            )
        return result

    monkeypatch.setattr(
        ha_actions, "prepare_service_dispatch", change_after_preparation
    )
    result = await NativeFunction()._async_execute_native_plan(
        hass, plan, SimpleNamespace(context=context), []
    )
    assert result.get("success") is not True
    assert calls == []
