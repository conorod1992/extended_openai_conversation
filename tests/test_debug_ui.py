"""Tests for the request-debug websocket and UI setup."""

from __future__ import annotations

from datetime import timedelta
from inspect import unwrap
from types import SimpleNamespace
from typing import Any, cast

import pytest

from custom_components.extended_openai_conversation_responses import debug_ui
from custom_components.extended_openai_conversation_responses.const import DOMAIN
from homeassistant.exceptions import HomeAssistantError


class _Connection:
    def __init__(self, *, is_admin: bool = True) -> None:
        self.user = SimpleNamespace(is_admin=is_admin)
        self.results: list[tuple[int, Any]] = []
        self.errors: list[tuple[int, str, str]] = []

    def send_result(self, msg_id: int, result: Any) -> None:
        self.results.append((msg_id, result))

    def send_error(self, msg_id: int, code: str, message: str) -> None:
        self.errors.append((msg_id, code, message))


class _Manager:
    def __init__(self) -> None:
        self.enabled = False
        self.limit = 10
        self.configure_calls: list[tuple[Any, Any]] = []
        self.clear_calls = 0

    def status(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "limit": self.limit}

    def configure(
        self, *, enabled: Any, limit: Any, capture_camera_frames: bool | None = None
    ) -> None:
        self.configure_calls.append((enabled, limit))
        if enabled is not None:
            self.enabled = enabled
        if limit is not None:
            self.limit = limit

    def clear(self) -> int:
        self.clear_calls += 1
        return 3

    def get_capture(self, debug_id: str) -> None:
        return None


async def _call_websocket(hass: Any, connection: Any, msg: dict[str, Any]) -> None:
    """Invoke the coroutine beneath Home Assistant's async_response scheduler."""
    handler = unwrap(debug_ui.websocket_request_debug)
    await handler(hass, connection, msg)


@pytest.fixture
def retained_debug_run(hass):
    """Create a retained run owned by a conversation agent."""
    entry = _entry("entry/one", _subentry("agent#1", title="Agent"))
    hass.config_entries.async_get_entry.side_effect = lambda entry_id: (
        entry if entry_id == entry.entry_id else None
    )
    manager = debug_ui.get_debug_manager(hass, "entry/one", "agent#1")
    trace = manager.begin(
        entry_id="entry/one",
        subentry_id="agent#1",
        user_input={"text": "Private question"},
        incoming_conversation_id=None,
    )
    manager.finish(trace, successful=True)
    return manager, trace


@pytest.mark.parametrize(
    ("action", "options", "error"),
    [
        ("inspect", {}, "Debug run not found"),
        ("inspect", {"debug_id": "missing"}, "Debug run not found"),
        ("inspect", {"path": [999]}, "Retained field not found"),
        ("download", {}, "An authenticated Home Assistant session is required"),
    ],
)
async def test_websocket_rejects_unavailable_private_capture(
    hass, retained_debug_run, action, options, error
):
    _, trace = retained_debug_run
    connection = _Connection()
    message = {
        "id": 20,
        "action": action,
        "entry_id": trace.entry_id,
        "subentry_id": trace.subentry_id,
        "debug_id": trace.debug_id,
        **options,
    }
    if action == "inspect" and not options:
        del message["debug_id"]
    await _call_websocket(hass, connection, message)
    assert connection.errors == [(20, "invalid_request", error)]
    assert connection.results == []


async def test_websocket_inspects_and_signs_private_capture(
    hass, retained_debug_run, monkeypatch
):
    _, trace = retained_debug_run
    connection = _Connection()
    connection.refresh_token_id = "admin-session"
    message = {
        "id": 21,
        "entry_id": trace.entry_id,
        "subentry_id": trace.subentry_id,
        "debug_id": trace.debug_id,
        "action": "inspect",
    }
    await _call_websocket(hass, connection, message)
    [(request_id, root)] = connection.results
    assert request_id == 21
    assert root["kind"] == "object"
    assert root["retained_provider_requests"] == 0
    key_index = next(
        item["index"] for item in root["entries"] if item["name"] == "user_input"
    )
    await _call_websocket(
        hass, connection, {**message, "path": [key_index], "key": True}
    )
    assert connection.results[-1][1]["text"] == "user_input"

    def sign(signing_hass, path, expiration, *, refresh_token_id):
        assert signing_hass is hass
        assert path.endswith(f"/entry%2Fone/agent%231/{trace.debug_id}")
        assert expiration == timedelta(seconds=45)
        assert refresh_token_id == "admin-session"
        return "signed-export"

    monkeypatch.setattr(debug_ui, "async_sign_path", sign)
    await _call_websocket(hass, connection, {**message, "action": "download"})
    assert connection.errors == []
    assert connection.results[-1] == (21, {"path": "signed-export"})


def _subentry(
    subentry_id: str,
    *,
    title: str,
    subentry_type: str = "conversation",
) -> SimpleNamespace:
    return SimpleNamespace(
        subentry_id=subentry_id,
        subentry_type=subentry_type,
        title=title,
    )


def _entry(
    entry_id: str,
    *subentries: SimpleNamespace,
    domain: str = DOMAIN,
) -> SimpleNamespace:
    return SimpleNamespace(
        entry_id=entry_id,
        domain=domain,
        subentries={item.subentry_id: item for item in subentries},
    )


def test_agents_filters_non_conversation_subentries_and_sorts_titles() -> None:
    entries = [
        _entry(
            "entry-1",
            _subentry("beta", title="beta"),
            _subentry("ignored", title="Ignored", subentry_type="ai_task_data"),
        ),
        _entry("entry-2", _subentry("alpha", title="Alpha")),
    ]
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_entries=lambda domain: entries if domain == DOMAIN else []
        )
    )

    assert debug_ui._agents(cast(Any, hass)) == [
        {"entry_id": "entry-2", "subentry_id": "alpha", "title": "Alpha"},
        {"entry_id": "entry-1", "subentry_id": "beta", "title": "beta"},
    ]


def test_manager_validates_entry_and_conversation_subentry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    valid = _entry("entry", _subentry("agent", title="Agent"))
    wrong_domain = _entry(
        "wrong-domain",
        _subentry("agent", title="Agent"),
        domain="other",
    )
    wrong_type = _entry(
        "wrong-type",
        _subentry("task", title="Task", subentry_type="ai_task_data"),
    )
    entries = {
        valid.entry_id: valid,
        wrong_domain.entry_id: wrong_domain,
        wrong_type.entry_id: wrong_type,
    }
    hass = SimpleNamespace(
        config_entries=SimpleNamespace(
            async_get_entry=lambda entry_id: entries.get(entry_id)
        )
    )

    with pytest.raises(
        HomeAssistantError, match="entry_id and subentry_id are required"
    ):
        debug_ui._manager(cast(Any, hass), {"entry_id": "entry"})

    for entry_id in ("missing", "wrong-domain"):
        with pytest.raises(HomeAssistantError, match="Integration entry not found"):
            debug_ui._manager(
                cast(Any, hass),
                {"entry_id": entry_id, "subentry_id": "agent"},
            )

    for entry_id, subentry_id in (("entry", "missing"), ("wrong-type", "task")):
        with pytest.raises(HomeAssistantError, match="Conversation agent not found"):
            debug_ui._manager(
                cast(Any, hass),
                {"entry_id": entry_id, "subentry_id": subentry_id},
            )

    sentinel = object()
    monkeypatch.setattr(debug_ui, "get_debug_manager", lambda *args: sentinel)
    assert (
        debug_ui._manager(
            cast(Any, hass),
            {"entry_id": "entry", "subentry_id": "agent"},
        )
        is sentinel
    )


@pytest.mark.asyncio
async def test_websocket_rejects_non_admin_before_accessing_debug_state() -> None:
    connection = _Connection(is_admin=False)

    await _call_websocket(
        cast(Any, SimpleNamespace()),
        cast(Any, connection),
        {"id": 1, "action": "status"},
    )

    assert connection.results == []
    assert connection.errors == [(1, "unauthorized", "Administrator required")]


@pytest.mark.asyncio
async def test_websocket_agents_does_not_require_agent_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _Connection()
    monkeypatch.setattr(
        debug_ui,
        "_agents",
        lambda hass: [{"entry_id": "entry", "subentry_id": "agent", "title": "Agent"}],
    )

    await _call_websocket(
        cast(Any, SimpleNamespace()),
        cast(Any, connection),
        {"id": 2, "action": "agents"},
    )

    assert connection.errors == []
    assert connection.results == [
        (
            2,
            {
                "agents": [
                    {"entry_id": "entry", "subentry_id": "agent", "title": "Agent"}
                ]
            },
        )
    ]


@pytest.mark.asyncio
async def test_websocket_status_configure_runs_and_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _Manager()
    monkeypatch.setattr(debug_ui, "_manager", lambda hass, msg: manager)
    monkeypatch.setattr(
        debug_ui,
        "debug_run_summaries",
        lambda current: [{"debug_id": "run-1"}] if current is manager else [],
    )
    hass = cast(Any, SimpleNamespace())

    connection = _Connection()
    await _call_websocket(
        hass,
        cast(Any, connection),
        {"id": 3, "action": "status"},
    )
    assert connection.results[-1] == (3, {"enabled": False, "limit": 10})

    await _call_websocket(
        hass,
        cast(Any, connection),
        {"id": 4, "action": "configure", "enabled": True, "limit": 25},
    )
    assert manager.configure_calls == [(True, 25)]
    assert connection.results[-1] == (4, {"enabled": True, "limit": 25})

    await _call_websocket(
        hass,
        cast(Any, connection),
        {"id": 5, "action": "runs"},
    )
    assert connection.results[-1] == (
        5,
        {"runs": [{"debug_id": "run-1"}], "enabled": True, "limit": 25},
    )

    await _call_websocket(
        hass,
        cast(Any, connection),
        {"id": 6, "action": "clear", "confirm": True},
    )
    assert manager.clear_calls == 1
    assert connection.results[-1] == (
        6,
        {"deleted": 3, "enabled": True, "limit": 25},
    )


@pytest.mark.asyncio
async def test_websocket_get_bounds_provider_page_and_reports_missing_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = _Manager()
    calls: list[tuple[str, int, int]] = []

    def trace_page(
        current: object,
        debug_id: str,
        *,
        provider_offset: int,
        provider_limit: int,
        providers_only: bool,
    ) -> dict[str, Any] | None:
        assert current is manager
        assert providers_only is False
        calls.append((debug_id, provider_offset, provider_limit))
        if debug_id == "missing":
            return None
        return {"debug_id": debug_id, "provider_requests": []}

    monkeypatch.setattr(debug_ui, "_manager", lambda hass, msg: manager)
    monkeypatch.setattr(debug_ui, "debug_trace_page", trace_page)
    hass = cast(Any, SimpleNamespace())
    connection = _Connection()

    await _call_websocket(
        hass,
        cast(Any, connection),
        {
            "id": 7,
            "action": "get",
            "debug_id": "run-1",
            "provider_offset": -50,
            "provider_limit": debug_ui.MANAGEMENT_DEBUG_PROVIDER_PAGE_MAX + 100,
        },
    )
    assert calls[-1] == (
        "run-1",
        0,
        debug_ui.MANAGEMENT_DEBUG_PROVIDER_PAGE_MAX,
    )
    assert connection.results[-1] == (
        7,
        {"trace": {"debug_id": "run-1", "provider_requests": []}},
    )

    await _call_websocket(
        hass,
        cast(Any, connection),
        {"id": 8, "action": "get", "debug_id": "missing", "provider_limit": 0},
    )
    assert calls[-1] == ("missing", 0, 1)
    assert connection.errors[-1] == (8, "invalid_request", "Debug run not found")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("msg", "message"),
    [
        ({"id": 9, "action": "get"}, "debug_id is required"),
        (
            {"id": 10, "action": "clear", "confirm": False},
            "Explicit confirmation is required",
        ),
        ({"id": 11, "action": "unknown"}, "Unknown debug action: unknown"),
    ],
)
async def test_websocket_translates_request_errors(
    monkeypatch: pytest.MonkeyPatch,
    msg: dict[str, Any],
    message: str,
) -> None:
    monkeypatch.setattr(debug_ui, "_manager", lambda hass, current: _Manager())
    connection = _Connection()

    await _call_websocket(cast(Any, SimpleNamespace()), cast(Any, connection), msg)

    assert connection.results == []
    assert connection.errors == [(msg["id"], "invalid_request", message)]


@pytest.mark.asyncio
async def test_websocket_translates_runtime_and_value_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = _Connection()

    def fail_manager(hass: object, msg: object) -> object:
        raise RuntimeError("manager unavailable")

    monkeypatch.setattr(debug_ui, "_manager", fail_manager)
    await _call_websocket(
        cast(Any, SimpleNamespace()),
        cast(Any, connection),
        {"id": 12, "action": "status"},
    )
    assert connection.errors[-1] == (12, "invalid_request", "manager unavailable")

    manager = _Manager()
    monkeypatch.setattr(debug_ui, "_manager", lambda hass, msg: manager)
    await _call_websocket(
        cast(Any, SimpleNamespace()),
        cast(Any, connection),
        {
            "id": 13,
            "action": "get",
            "debug_id": "run",
            "provider_offset": "not-an-integer",
        },
    )
    assert connection.errors[-1][0:2] == (13, "invalid_request")


@pytest.mark.asyncio
async def test_setup_debug_ui_registers_assets_and_command_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asset_calls = 0
    command_calls: list[object] = []

    async def register_frontend_assets(hass: Any) -> None:
        nonlocal asset_calls
        asset_calls += 1

    monkeypatch.setattr(
        debug_ui, "async_register_frontend_assets", register_frontend_assets
    )
    monkeypatch.setattr(
        debug_ui.websocket_api,
        "async_register_command",
        lambda hass, command: command_calls.append(command),
    )
    views: list[object] = []
    hass = SimpleNamespace(data={}, http=SimpleNamespace(register_view=views.append))

    await debug_ui.async_setup_debug_ui(cast(Any, hass))
    await debug_ui.async_setup_debug_ui(cast(Any, hass))

    assert asset_calls == 1
    assert command_calls == [debug_ui.websocket_request_debug]
    assert len(views) == 1
    assert isinstance(views[0], debug_ui.DebugDownloadView)
