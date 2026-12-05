"""Queue admission owns permission, current eligibility and atomic insertion."""

import ast
import asyncio
import inspect
import textwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from custom_components.extended_openai_conversation_responses import intercom
from custom_components.extended_openai_conversation_responses.ha_permissions import bind_active_ha_context
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError

KITCHEN = "assist_satellite.kitchen"
HALL = "assist_satellite.hall"


@pytest.fixture
def admission(hass, monkeypatch):
    manager = intercom.IntercomManager(hass)
    manager._enabled = True
    monkeypatch.setattr(manager, "_refresh_state_listener", lambda: None)
    monkeypatch.setattr(manager, "_schedule_drain", lambda _: None)
    monkeypatch.setattr(
        intercom.er, "async_get", lambda _: SimpleNamespace(async_get=lambda _: None)
    )
    states = [
        SimpleNamespace(
            entity_id=KITCHEN,
            attributes={"supported_features": intercom.ANNOUNCE_FEATURE},
        )
    ]
    hass.states.async_all.side_effect = lambda _: list(states)
    hass.states.get.return_value = SimpleNamespace(state="responding")
    monkeypatch.setattr(
        intercom, "async_call_later", MagicMock(return_value=lambda: None)
    )
    check = MagicMock(return_value=True)
    user = SimpleNamespace(
        is_active=True, permissions=SimpleNamespace(check_entity=check)
    )
    hass.auth.async_get_user = AsyncMock(return_value=user)
    return manager, states, user, check


def assert_no_admission(manager):
    assert manager.history() == []
    assert manager._queues == {}
    assert manager._expiry_by_message == {}


@pytest.mark.parametrize("arguments", [
    {"whole_home": "false"},
    {"whole_home": 1},
    {"entity_ids": "assist_satellite.kitchen"},
    {"entity_ids": [KITCHEN, 7]},
    {"entity_ids": [KITCHEN, "assist_satellite.missing"]},
    {"entity_ids": [KITCHEN], "ttl_seconds": True},
])
async def test_invalid_request_cannot_partially_admit(hass, admission, arguments):
    manager, *_ = admission
    with pytest.raises(HomeAssistantError):
        await manager.async_send("Dinner", context=Context(), **arguments)
    assert_no_admission(manager)
    hass.services.async_call.assert_not_awaited()


async def test_timer_registration_failure_leaves_no_admission(admission, monkeypatch):
    manager, *_ = admission
    activate = MagicMock()
    monkeypatch.setattr(manager, "_schedule_drain", activate)
    monkeypatch.setattr(intercom, "async_call_later", MagicMock(side_effect=RuntimeError("timer unavailable")))
    with pytest.raises(RuntimeError, match="timer unavailable"):
        await manager.async_send("Dinner", context=Context(), whole_home=True)
    assert_no_admission(manager)
    activate.assert_not_called()


async def test_malformed_capability_isolated_and_unreadable_target_is_generic(
    hass, admission
):
    manager, states, _, check = admission
    states.append(SimpleNamespace(entity_id=HALL, attributes={"supported_features": "broken"}))
    result = await manager.async_send("Dinner", context=Context(), whole_home=True)
    assert result["targets"] == [KITCHEN]
    check.side_effect = lambda entity, policy: entity != KITCHEN or policy == "control"
    with pytest.raises(HomeAssistantError, match="permission") as err:
        await manager.async_send("Private", context=Context(user_id="restricted"), whole_home=True)
    assert KITCHEN not in str(err.value)
    assert [item["id"] for item in manager.history()] == [result["id"]]
    hass.services.async_call.assert_not_awaited()


async def test_admission_retains_bound_context_and_complete_membership(admission, monkeypatch):
    manager, states, _, _ = admission
    states.append(SimpleNamespace(entity_id=HALL, attributes={"supported_features": intercom.ANNOUNCE_FEATURE}))
    context = Context(user_id="restricted")
    observed = []

    def activate(_):
        observed.append((
            {entity_id: queue[0].id for entity_id, queue in manager._queues.items()},
            set(manager._expiry_by_message),
            [queue[0].context for queue in manager._queues.values()],
        ))

    activation = MagicMock(side_effect=activate)
    monkeypatch.setattr(manager, "_schedule_drain", activation)
    with bind_active_ha_context(context):
        result = await manager.async_send("Dinner", whole_home=True)
    assert result["targets"] == [HALL, KITCHEN]
    assert activation.call_args_list == [call(HALL), call(KITCHEN)]
    assert observed == [({HALL: result["id"], KITCHEN: result["id"]}, {result["id"]}, [context, context])] * 2


async def test_named_resolution_ignores_unreadable_names_and_reports_no_id(admission, monkeypatch):
    manager, states, _, check = admission
    states.append(SimpleNamespace(entity_id=HALL, attributes={"supported_features": intercom.ANNOUNCE_FEATURE}))
    private = {"id": HALL, "name": "Private", "aliases": ["Kitchen"]}
    kitchen = {"id": KITCHEN, "name": "Kitchen", "aliases": []}
    monkeypatch.setattr(manager, "catalog", lambda *, entity_ids=None: {
        "satellites": [item for item in (private, kitchen) if entity_ids is None or item["id"] in entity_ids],
        "areas": [], "devices": [], "labels": [], "floors": [],
    })
    check.side_effect = lambda entity, policy: entity != HALL or policy == "control"
    caller = Context(user_id="restricted")

    with pytest.raises(HomeAssistantError, match="Unknown Broadcast destination") as err:
        await manager.async_send("Dinner", destination="Private", context=caller)
    assert HALL not in str(err.value)
    assert_no_admission(manager)
    result = await manager.async_send("Dinner", destination="Kitchen", context=caller)
    assert result["targets"] == [KITCHEN]


async def test_admission_veto_cancels_prepared_timer(admission, monkeypatch):
    manager, *_ = admission
    cancel = MagicMock()
    monkeypatch.setattr(intercom, "async_call_later", MagicMock(return_value=cancel))

    def veto():
        raise HomeAssistantError("permission changed")

    with pytest.raises(HomeAssistantError, match="permission changed"):
        await manager.async_send("Dinner", context=Context(), whole_home=True, _admission_started=veto)
    assert_no_admission(manager)
    cancel.assert_called_once_with()


@pytest.mark.parametrize("message", ["...", "!!!", "…"])
async def test_punctuation_is_rejected_before_authorization_and_queue(admission, message):
    manager, _, _, check = admission
    with pytest.raises(HomeAssistantError, match="letter or number"):
        await manager.async_send(message, whole_home=True, context=Context(user_id="restricted"))
    assert_no_admission(manager)
    check.assert_not_called()


async def test_direct_send_cannot_bypass_control_permission(hass, admission):
    manager, _, _, check = admission
    check.return_value = False
    rejected = False
    try:
        await manager.async_send(
            "Dinner", whole_home=True, context=Context(user_id="restricted")
        )
    except HomeAssistantError:
        rejected = True
    assert rejected, "public queue admission must authorize the concrete recipients"
    assert_no_admission(manager)
    # The next permitted action creates exactly one admission, without stale state.
    check.return_value = True
    result = await manager.async_send(
        "Allowed", whole_home=True, context=Context(user_id="restricted")
    )
    assert [item["id"] for item in manager.history()] == [result["id"]]
    assert len(manager._queues[KITCHEN]) == 1
    hass.auth.async_get_user.assert_awaited_with("restricted")


@pytest.mark.parametrize(
    "change", ["disabled", "closed", "capacity", "disappeared", "cancelled", "joined"]
)
async def test_permission_await_rechecks_admission_without_expanding_targets(
    hass, admission, change, monkeypatch
):
    manager, states, user, check = admission
    entered, release = asyncio.Event(), asyncio.Event()

    async def lookup(_):
        entered.set()
        await release.wait()
        return user

    hass.auth.async_get_user.side_effect = lookup
    send = asyncio.create_task(
        manager.async_send("Dinner", whole_home=True, context=Context(user_id="user"))
    )
    await asyncio.wait_for(entered.wait(), 1)
    if change == "disabled":
        manager._enabled = False
    elif change == "closed":
        manager._closed = True
    elif change == "capacity":
        monkeypatch.setattr(intercom, "MAX_BROADCAST_MESSAGES", 0)
    elif change == "disappeared":
        states.clear()
    elif change == "joined":
        states.append(
            SimpleNamespace(
                entity_id=HALL,
                attributes={"supported_features": intercom.ANNOUNCE_FEATURE},
            )
        )
    else:
        send.cancel()
    release.set()
    if change == "joined":
        result = await send
        assert result["targets"] == [KITCHEN]
        assert set(manager._queues) == {KITCHEN}
        assert len(manager.history()) == 1
    else:
        with pytest.raises(
            asyncio.CancelledError if change == "cancelled" else HomeAssistantError
        ):
            await send
        assert_no_admission(manager)
    assert check.call_args_list == (
        [] if change == "cancelled" else [call(KITCHEN, "control"), call(KITCHEN, "read")]
    )


async def test_authorization_oracle_detects_removed_manager_boundary(
    hass, admission, monkeypatch
):
    tree = ast.parse(
        textwrap.dedent(inspect.getsource(intercom.IntercomManager.async_send))
    )
    function = tree.body[0]
    permission_check = next(
        node
        for node in function.body
        if isinstance(node, ast.Expr)
        and ast.unparse(node.value) == "require_broadcast_targets(user, authorized)"
    )
    function.body.remove(permission_check)
    namespace = dict(vars(intercom))
    exec(
        compile(
            ast.fix_missing_locations(tree), "<removed-manager-authorization>", "exec"
        ),
        namespace,
    )
    monkeypatch.setattr(intercom.IntercomManager, "async_send", namespace["async_send"])
    with pytest.raises(AssertionError, match="public queue admission must authorize"):
        await test_direct_send_cannot_bypass_control_permission(hass, admission)


async def test_post_permission_oracle_detects_removed_state_recheck(
    hass, admission, monkeypatch
):
    tree = ast.parse(
        textwrap.dedent(inspect.getsource(intercom.IntercomManager.async_send))
    )
    function = tree.body[0]
    checks = [
        node
        for node in function.body
        if isinstance(node, ast.If) and ast.unparse(node.test) == "not self._enabled"
    ]
    assert len(checks) == 2
    function.body.remove(checks[1])
    namespace = dict(vars(intercom))
    exec(
        compile(
            ast.fix_missing_locations(tree), "<removed-post-permission-check>", "exec"
        ),
        namespace,
    )
    monkeypatch.setattr(intercom.IntercomManager, "async_send", namespace["async_send"])
    with pytest.raises(pytest.fail.Exception, match="DID NOT RAISE"):
        await test_permission_await_rechecks_admission_without_expanding_targets(
            hass, admission, "disabled", monkeypatch
        )
