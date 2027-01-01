"""Camera still transport, action isolation and diagnostic retention."""

import asyncio
from base64 import b64decode
from hashlib import sha256
from inspect import unwrap
from io import BytesIO
import json
from struct import pack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import zlib

from aiohttp import web
import httpx
from PIL import Image, ImageDraw
import pytest

from custom_components.extended_openai_conversation_responses import (
    camera_inspection as inspection,
    debug,
    debug_ui,
)
from custom_components.extended_openai_conversation_responses.const import (
    API_MODE_CHAT_COMPLETIONS,
    API_MODE_RESPONSES,
    CONF_API_MODE,
    CONF_BASE_URL,
    CONF_CHAT_MODEL,
    CONF_WEB_SEARCH,
    DOMAIN,
)
from custom_components.extended_openai_conversation_responses.debug_inspection import (
    export_chunks,
)
from custom_components.extended_openai_conversation_responses.entity import (
    _convert_content_to_responses_param,
)
from custom_components.extended_openai_conversation_responses.ha_permissions import (
    bind_active_ha_context,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    make_tool_result_content,
    tool_result_data,
)
from homeassistant.components import camera, conversation
from homeassistant.components.http.const import KEY_HASS_USER
from homeassistant.core import Context
from homeassistant.exceptions import HomeAssistantError
from tests.test_responses_api import (
    FakeStream,
    _completed_event,
    _control_entity,
    _event,
    _function_call,
)

ENTITY = "camera.front_door"
EXPOSED = [{"entity_id": ENTITY, "name": "Front door"}]


def _wire_json(kwargs):
    """Scan all SDK arguments for image retention, including transport options."""
    def transport(value):
        assert isinstance(value, httpx.Timeout)
        assert 0 < value.connect <= 5 and 0 < value.read <= 180
        return value.as_dict()

    return json.dumps(kwargs, default=transport)
WRITE_TOOL = {
    "spec": {
        "name": "open_gate",
        "description": "Open the gate",
        "parameters": {"type": "object", "properties": {}},
    },
    "function": {"type": "native", "name": "unused"},
}


def _image(*, color=(35, 40, 42), size=(1100, 700), metadata=False):
    with Image.new("RGB", size, color) as image:
        ImageDraw.Draw(image).rectangle((600, 510, 718, 597), fill=(124, 75, 43))
        buffer = BytesIO()
        exif = Image.Exif()
        if metadata:
            exif[270] = "private EXIF metadata"
        image.save(buffer, "JPEG", exif=exif)
        return buffer.getvalue()


@pytest.fixture
def still(hass, monkeypatch):
    """A simulated exposed native camera whose capture and authority can change."""
    data = SimpleNamespace(
        exposed=True,
        source=Mock(available=True, is_on=True),
        user=Mock(id="signed-in", is_active=True, is_admin=True),
        route=True,
        registry_id="camera-registry-id",
    )
    hass.data[inspection.DATA_EXPOSED_ENTITIES] = {}
    hass.auth.async_get_user.return_value = data.user
    data.user.permissions.check_entity.return_value = True
    monkeypatch.setattr(inspection, "async_should_expose", lambda *_: data.exposed)
    monkeypatch.setattr(inspection, "_current_camera", lambda *_: data.source)
    monkeypatch.setattr(inspection, "_registry_id", lambda *_: data.registry_id)
    monkeypatch.setattr(
        inspection,
        "get_entity_prompt_metadata",
        lambda *_: SimpleNamespace(aliases=("Porch",), area_id=None),
    )
    monkeypatch.setattr(inspection.area_registry, "async_get", lambda *_: None)
    data.fetch = AsyncMock(return_value=SimpleNamespace(content=_image(metadata=True)))
    monkeypatch.setattr(camera, "async_get_image", data.fetch)
    return data


def _calls(*calls):
    return FakeStream(
        [
            event
            for name, args, call_id in calls
            for item in [_function_call(name, json.dumps(args), call_id)]
            for event in (
                _event("response.output_item.added", item=item),
                _event("response.output_item.done", item=item),
            )
        ]
        + [_completed_event()]
    )


def _answer():
    return FakeStream(
        [
            _event(
                "response.output_text.delta", delta="There is a parcel in the still."
            ),
            _completed_event(),
        ]
    )


def _camera_call(call_id="inspect"):
    return (inspection.CAMERA_TOOL, {"entity_id": ENTITY}, call_id)


def _agent(hass, streams):
    entity, chat_log, create = _control_entity(hass, API_MODE_RESPONSES, streams)
    entity.subentry.subentry_id = "assistant"
    entity.subentry.subentry_type = "conversation"
    entity.subentry.data.update(
        {CONF_CHAT_MODEL: "gpt-6.1-terra", CONF_WEB_SEARCH: True}
    )
    sdk = entity.entry.runtime_data
    sdk.base_url = "https://api.openai.com/v1/"
    sdk.embeddings = SimpleNamespace(create=AsyncMock())
    sdk.with_options = Mock(return_value=sdk)
    entity.entry.runtime_data = debug.DebugOpenAIClientProxy(sdk)
    entity.entry.entry_id = "provider"
    entity.entry.data = {}
    entity.entry.domain = DOMAIN
    entity.entry.subentries = {"assistant": entity.subentry}
    hass.config_entries.async_get_entry.return_value = entity.entry
    entity._execute_function_tool = AsyncMock(
        return_value=make_tool_result_content(
            agent_id=entity.entity_id,
            tool_call_id="write",
            tool_name="open_gate",
            tool_result={"result": "done"},
        )
    )
    return entity, chat_log, create, sdk


@pytest.mark.parametrize("capture", [False, True])
@pytest.mark.parametrize("user_id", [None, "signed-in"])
@pytest.mark.parametrize("model", ["gpt-6.1-terra", "gpt-6.3-astra"])
async def test_image_only_on_wire_once(hass, still, capture, user_id, model, request):
    entity, chat, create, sdk = _agent(
        hass, [_calls(_camera_call()), _answer(), _answer()]
    )
    entity.subentry.data[CONF_CHAT_MODEL] = model
    manager = debug.get_debug_manager(hass, "provider", "assistant")
    manager.configure(enabled=True, capture_camera_frames=capture)
    with (
        bind_active_ha_context(Context(user_id=user_id)),
        debug.request_debug_trace(
            entity, {"text": "Is there a parcel?"}, None
        ) as trace,
    ):
        request.addfinalizer(trace.clear_camera_frame)
        decision = await entity._async_handle_chat_log(
            chat,
            [WRITE_TOOL],
            EXPOSED,
            conditional_continue=True,
            camera_route_is_current=lambda: still.route,
        )
    assert decision is False
    first, sent = (call.kwargs for call in create.await_args_list)
    assert first["model"] == sent["model"] == model
    assert inspection.CAMERA_TOOL in {tool.get("name") for tool in first["tools"]}
    assert any(tool["type"] == "web_search" for tool in first["tools"])
    assert "tools" not in sent and "tool_choice" not in sent and sent["store"] is False
    output = next(
        item for item in sent["input"] if item.get("type") == "function_call_output"
    )
    assert output["call_id"] == "inspect"
    assert output["output"][1]["type"] == "input_image"
    assert output["output"][1]["detail"] == "high"
    wire = output["output"][1]["image_url"]
    jpeg = b64decode(wire.split(",")[1])
    assert b"private EXIF metadata" not in jpeg
    assert wire not in json.dumps(trace.as_dict())
    assert "base64" not in json.dumps(_convert_content_to_responses_param(chat.content))
    assert "retrieved at" in output["output"][0]["text"].lower()
    assert "capture time unknown" in output["output"][0]["text"].lower()
    if capture:
        assert trace.camera_frame.data == jpeg
        exported = json.loads(b"".join(export_chunks(trace, frame=trace.camera_frame)))
        assert b64decode(exported["camera_frame"]["data"]) == jpeg
    else:
        assert trace.camera_frame is None
    assert "camera_frame" not in json.loads(b"".join(export_chunks(trace)))
    sdk.with_options.assert_called_once_with(max_retries=0)
    still.fetch.assert_awaited_once()
    entity._execute_function_tool.assert_not_awaited()
    assert hass.auth.async_get_user.await_count == (2 if user_id else 0)
    chat.async_add_user_content(conversation.UserContent(content="Thanks"))
    await entity._async_handle_chat_log(
        chat, [], EXPOSED, camera_route_is_current=lambda: True
    )
    assert wire not in _wire_json(create.await_args.kwargs)


async def test_camera_egress_rechecks_other_tool_evidence(hass, still, monkeypatch):
    entity, chat, create, _ = _agent(hass, [_calls(_camera_call()), _answer()])
    allowed = True
    authorize = inspection.CameraInspection.authorized_to_send

    async def revoke_during_camera_authorization(self, frame):
        nonlocal allowed
        result = await authorize(self, frame)
        allowed = False
        return result

    def verify():
        if not allowed:
            raise HomeAssistantError("History access changed")

    monkeypatch.setattr(inspection.CameraInspection, "authorized_to_send", revoke_during_camera_authorization)
    with pytest.raises(HomeAssistantError, match="could not complete the camera inspection"):
        await entity._async_handle_chat_log(
            chat, [], EXPOSED, camera_route_is_current=lambda: True, before_provider_request=verify
        )
    assert create.await_count == 1
    assert not allowed


def test_camera_menu_rejects_stale_offers_before_capture(hass, still):
    visible = [dict(EXPOSED[0])]
    menu = inspection.CameraMenu(inspection.camera_tool(hass, visible), lambda: visible)
    assert menu.current(hass)
    assert not inspection.CameraMenu(None, lambda: visible).current(hass)
    visible[0]["name"] = "Different door"
    assert not menu.current(hass)
    visible.clear()
    assert not menu.current(hass)
    still.fetch.assert_not_awaited()


@pytest.mark.parametrize(
    "args", [None, {}, {"entity_id": "camera.other"}, {"entity_id": ENTITY, "extra": 1}]
)
async def test_invalid_camera_arguments_never_capture(hass, still, args):
    _, sources = inspection.camera_tool(hass, EXPOSED)
    checker = inspection.CameraInspection(hass, lambda: True, sources)
    with bind_active_ha_context(Context(user_id=still.user.id)):
        assert await checker.acquire(args) is None
    assert checker.diagnostics == {"outcome": "invalid_camera"}
    still.fetch.assert_not_awaited()


async def test_camera_continuation_cannot_retry_after_revocation(hass, still):
    _, sources = inspection.camera_tool(hass, EXPOSED)
    checker = inspection.CameraInspection(hass, lambda: True, sources)
    items = [{"type": "function_call_output", "call_id": "one", "output": "receipt"}]
    with bind_active_ha_context(Context(user_id=still.user.id)):
        frame = await checker.acquire({"entity_id": ENTITY})
        assert frame is not None
        continuation = inspection.CameraContinuation(checker, frame, "one", "receipt")
        still.user.permissions.check_entity.return_value = False
        with pytest.raises(HomeAssistantError, match="Camera access"):
            await continuation.wire_input(items)
        still.user.permissions.check_entity.return_value = True
        with pytest.raises(HomeAssistantError, match="already used"):
            await continuation.wire_input(items)
    assert items[0]["output"] == "receipt"
    still.fetch.assert_awaited_once()


@pytest.mark.parametrize("change", ["source", "registry", "during_auth"])
async def test_offered_camera_identity_is_bound_before_selection(hass, still, change):
    definition, sources = inspection.camera_tool(hass, EXPOSED)
    assert "camera-registry-id" not in json.dumps(definition)
    checker = inspection.CameraInspection(hass, lambda: True, sources)
    original = still.source
    if change == "source":
        still.source = Mock(available=True, is_on=True)
    elif change == "registry":
        still.registry_id = "reassigned"
    else:
        async def change_while_authorizing(_user):
            still.source = Mock(available=True, is_on=True)
            return still.user

        hass.auth.async_get_user.side_effect = change_while_authorizing
    with bind_active_ha_context(Context(user_id=still.user.id)):
        assert await checker.acquire({"entity_id": ENTITY}) is None
    assert sources[ENTITY].source() is original
    assert checker.diagnostics["outcome"] == "camera_denied_or_unavailable"
    still.fetch.assert_not_awaited()


@pytest.mark.parametrize(
    "boundary", ["exposure", "read", "replacement", "registry", "route"]
)
async def test_changes_during_capture_block_egress(hass, still, boundary):
    entity, chat, create, _ = _agent(hass, [_calls(_camera_call()), _answer()])

    async def fetch(*args, **kwargs):
        if boundary == "exposure":
            still.exposed = False
        elif boundary == "read":
            still.user.permissions.check_entity.return_value = False
        elif boundary == "replacement":
            still.source = Mock(available=True, is_on=True)
        elif boundary == "registry":
            still.registry_id = "reassigned"
        else:
            still.route = False
        return SimpleNamespace(content=_image())

    still.fetch.side_effect = fetch
    with (
        bind_active_ha_context(Context(user_id=still.user.id)),
        pytest.raises(
            HomeAssistantError, match="could not complete the camera inspection"
        ),
    ):
        await entity._async_handle_chat_log(
            chat, [WRITE_TOOL], EXPOSED, camera_route_is_current=lambda: still.route
        )
    still.fetch.assert_awaited_once()
    assert create.await_count == 1
    assert "base64" not in json.dumps(_convert_content_to_responses_param(chat.content))


@pytest.mark.parametrize(
    "change",
    ["guest", "hidden", "denied", "unavailable", "chat", "compatible", "azure"],
)
async def test_no_fetch_for_ineligible_turn(hass, still, change):
    entity, chat, create, _ = _agent(
        hass, [_answer() if change != "denied" else _calls(_camera_call()), _answer()]
    )
    if change == "hidden":
        still.exposed = False
    elif change == "unavailable":
        still.source.available = False
    elif change == "guest":
        still.route = False
    elif change == "chat":
        entity.subentry.data[CONF_API_MODE] = API_MODE_CHAT_COMPLETIONS
        create.side_effect = [
            FakeStream(
                [
                    SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                delta=SimpleNamespace(
                                    content="No camera",
                                    tool_calls=None,
                                    role="assistant",
                                ),
                                finish_reason="stop",
                            )
                        ]
                    )
                ]
            )
        ]
        entity.subentry.data[CONF_WEB_SEARCH] = False
    elif change in {"compatible", "azure"}:
        entity.entry.data[CONF_BASE_URL] = "https://example.test/v1"
        if change == "azure":
            entity.entry.data["api_provider"] = "azure"
        entity.subentry.data[CONF_WEB_SEARCH] = False
    else:
        still.user.permissions.check_entity.return_value = False
    with bind_active_ha_context(Context(user_id=still.user.id)):
        await entity._async_handle_chat_log(
            chat, [], EXPOSED, camera_route_is_current=lambda: still.route
        )
    if change != "denied" and create.await_args_list:
        assert inspection.CAMERA_TOOL not in json.dumps(
            create.await_args_list[0].kwargs.get("tools")
        )
    still.fetch.assert_not_awaited()


@pytest.mark.parametrize(
    "order", ["camera-first", "write-first", "earlier-write", "duplicate", "injected"]
)
async def test_camera_action_boundary(hass, still, order):
    action = ("open_gate", {}, "write")
    call = _camera_call()
    streams = {
        "camera-first": [_calls(call, action), _answer()],
        "write-first": [_calls(action, call), _answer()],
        "earlier-write": [_calls(action), _calls(call), _answer()],
        "duplicate": [_calls(call, _camera_call("other")), _answer()],
        "injected": [_calls(call), _calls(action)],
    }[order]
    entity, chat, create, _ = _agent(hass, streams)
    pending = entity._async_handle_chat_log(
        chat, [WRITE_TOOL], EXPOSED, camera_route_is_current=lambda: True
    )
    if order == "injected":
        with pytest.raises(
            HomeAssistantError, match="could not complete the camera inspection"
        ):
            await pending
    else:
        await pending
    assert entity._execute_function_tool.await_count == int(order == "earlier-write")
    assert still.fetch.await_count == int(order == "injected")
    assert not create.await_args.kwargs.get("tools")


@pytest.mark.parametrize("route", ["disabled", "guest", "incompatible"])
@pytest.mark.parametrize("write_first", [False, True])
async def test_unavailable_camera_blocks_entire_batch(hass, still, route, write_first):
    calls = [_camera_call(), ("open_gate", {}, "write")]
    if write_first:
        calls.reverse()
    entity, chat, create, _ = _agent(hass, [_calls(*calls)])
    if route == "incompatible":
        entity.entry.data[CONF_BASE_URL] = "https://example.test/v1"
        entity.subentry.data[CONF_WEB_SEARCH] = False
    await entity._async_handle_chat_log(
        chat,
        [WRITE_TOOL],
        EXPOSED,
        camera_route_is_current=None if route == "disabled" else lambda: route != "guest",
    )
    create.assert_awaited_once()
    names = {tool.get("name") for tool in create.await_args.kwargs["tools"]}
    assert "open_gate" in names and inspection.CAMERA_TOOL not in names
    entity._execute_function_tool.assert_not_awaited()
    still.fetch.assert_not_awaited()
    assert sorted(
        (item.tool_call_id, tool_result_data(item)["result"]["status"])
        for item in chat.content
        if getattr(item, "tool_call_id", None)
    ) == [("inspect", "error"), ("write", "skipped")]
    assert "didn't run" in chat.content[-1].content


@pytest.mark.parametrize("enabled", [False, True])
async def test_configured_camera_name_keeps_ordinary_dispatch(hass, still, enabled):
    configured = {
        **WRITE_TOOL,
        "spec": {**WRITE_TOOL["spec"], "name": inspection.CAMERA_TOOL},
    }
    batch = _calls(("open_gate", {}, "write"), (inspection.CAMERA_TOOL, {}, "custom"))
    entity, chat, _, _ = _agent(hass, [batch, _answer()])
    entity._execute_function_tool.side_effect = [
        entity._execute_function_tool.return_value,
        make_tool_result_content(
            agent_id=entity.entity_id,
            tool_call_id="custom",
            tool_name=inspection.CAMERA_TOOL,
            tool_result={"result": "configured"},
        ),
    ]
    await entity._async_handle_chat_log(
        chat, [WRITE_TOOL, configured], EXPOSED, camera_route_is_current=lambda: enabled
    )
    assert [call.args[0] for call in entity._execute_function_tool.await_args_list] == [
        WRITE_TOOL,
        configured,
    ]
    still.fetch.assert_not_awaited()


@pytest.mark.parametrize("kind", ["RGBA", "WEBP", "P", "RGB", "LA"])
def test_hidden_pixels_cannot_change_camera_jpeg(kind):
    """Resolve transparency before resizing, including PNG transparency keys."""
    outputs = []
    for hidden in [(240, 30, 10), (10, 30, 240)]:
        size = (1408, 64)
        region = (0, 0, 704, 64)
        if kind == "P":
            src = Image.new("P", size, 1)
            src.putpalette([*hidden, 150, 150, 150])
            src.info["transparency"] = 0
            src.paste(0, region)
        elif kind == "RGB":
            src = Image.new("RGB", size, (150, 150, 150))
            src.info["transparency"] = hidden
            src.paste(hidden, region)
        elif kind == "LA":
            src = Image.new("LA", size, (150, 128))
            src.paste((hidden[0], 0), region)
        else:
            src = Image.new("RGBA", size, (150, 150, 150, 128))
            src.paste((*hidden, 0), region)
        buffer = BytesIO()
        if kind == "WEBP":
            src.save(buffer, "WEBP", lossless=True, exact=True)
        else:
            src.save(buffer, "PNG")
        jpeg, width, _ = inspection._prepare_image(buffer.getvalue())
        assert width == 1280
        with Image.open(BytesIO(jpeg)) as decoded:
            assert max(decoded.getpixel((40, 20))) < 4
            expected = 150 if kind in {"P", "RGB"} else 75
            assert abs(decoded.getpixel((980, 20))[0] - expected) < 3
        outputs.append(jpeg)
    assert outputs[0] == outputs[1]


@pytest.mark.parametrize(
    ("depth", "color_type", "key", "row"),
    [
        (2, 0, (2,), b"\xaa" * 4),
        (4, 0, (12,), b"\xcc" * 8),
        (16, 0, (40000,), pack(">H", 40000) * 16),
        (16, 2, (32768, 10000, 40000), pack(">HHH", 32768, 10000, 40000) * 16),
    ],
)
def test_png_transparency_keys_at_other_bit_depths_are_not_visible(
    depth, color_type, key, row
):
    """All 16 pixels equal the key in the file, before Pillow rescales them."""
    def chunk(name, body):
        return pack(">I", len(body)) + name + body + pack(">I", zlib.crc32(name + body))

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", pack(">IIBBBBB", 16, 1, depth, color_type, 0, 0, 0))
        + chunk(b"tRNS", b"".join(pack(">H", value) for value in key))
        + chunk(b"IDAT", zlib.compress(b"\0" + row))
        + chunk(b"IEND", b"")
    )
    with pytest.raises(inspection._UnusableImage, match="unsupported_transparency"):
        inspection._prepare_image(png)


@pytest.mark.parametrize("kind", ["PNG", "WEBP"])
def test_fully_transparent_camera_frame_has_no_visual_evidence(kind):
    buffer = BytesIO()
    Image.new("RGBA", (90, 90), (200, 30, 40, 0)).save(
        buffer, kind, lossless=True, exact=True
    )
    with pytest.raises(inspection._UnusableImage, match="transparent_frame"):
        inspection._prepare_image(buffer.getvalue())


@pytest.mark.parametrize(
    "reason",
    [
        "source_size",
        "pixel_limit",
        "placeholder",
        "invalid_image",
        "dark_frame",
        "animated_image",
        "payload_size",
    ],
)
def test_unusable_images_are_rejected(monkeypatch, reason):
    data = _image()
    if reason == "source_size":
        monkeypatch.setattr(inspection, "MAX_CAMERA_SOURCE_BYTES", 1)
    elif reason == "pixel_limit":
        monkeypatch.setattr(inspection, "MAX_CAMERA_PIXELS", 1)
    elif reason == "placeholder":
        monkeypatch.setattr(inspection, "_PLACEHOLDER_DIGEST", sha256(data).hexdigest())
    elif reason == "invalid_image":
        data = b"invalid"
    elif reason == "animated_image":
        buffer = BytesIO()
        with (
            Image.new("RGB", (4, 4), "red") as first,
            Image.new("RGB", (4, 4), "blue") as second,
        ):
            first.save(buffer, "PNG", save_all=True, append_images=[second])
        data = buffer.getvalue()
    elif reason == "payload_size":
        monkeypatch.setattr(inspection, "MAX_CAMERA_PAYLOAD_BYTES", 1)
    else:
        data = _image(color=(0, 0, 0), size=(90, 90))
    with pytest.raises(inspection._UnusableImage, match=reason):
        inspection._prepare_image(data)


@pytest.mark.parametrize(
    "failure,outcome",
    [
        ("bad_image", "invalid_image"),
        ("camera_exception", "still_unavailable"),
        ("replaced_camera", "camera_denied_or_unavailable"),
    ],
)
async def test_acquisition_failure_has_a_fixed_diagnostic(
    hass, still, failure, outcome
):
    source = still.source
    if failure == "bad_image":
        still.fetch.return_value = SimpleNamespace(content=b"invalid still")
    elif failure == "camera_exception":
        still.fetch.side_effect = HomeAssistantError("private camera URL")
    else:
        still.source = Mock(available=True, is_on=True)

    result = await inspection._async_acquire(
        hass, ENTITY, source, still.registry_id, inspection.monotonic() + 2
    )
    assert result == outcome
    assert still.fetch.await_count == (0 if failure == "replaced_camera" else 1)


async def test_failed_camera_fetch_sends_only_the_safe_receipt(hass, still):
    entity, chat, create, _ = _agent(hass, [_calls(_camera_call()), _answer()])
    still.fetch.side_effect = HomeAssistantError("private camera URL")
    with bind_active_ha_context(Context(user_id=still.user.id)):
        await entity._async_handle_chat_log(
            chat, [WRITE_TOOL], EXPOSED, camera_route_is_current=lambda: True
        )
    still.fetch.assert_awaited_once()
    assert create.await_count == 2
    followup = create.await_args.kwargs
    wire = json.dumps(followup["input"])
    assert "still_unavailable" in wire
    assert "private camera URL" not in wire
    assert "input_image" not in wire
    assert not followup.get("tools")
    entity._execute_function_tool.assert_not_awaited()


@pytest.mark.parametrize(
    "error", [HomeAssistantError("Missing source"), KeyError(ENTITY)]
)
def test_missing_camera_source_or_registry_entry(hass, monkeypatch, error):
    lookup = Mock(side_effect=error)
    monkeypatch.setattr(camera, "get_camera_from_entity_id", lookup)
    assert inspection._current_camera(hass, ENTITY) is None
    lookup.assert_called_once_with(hass, ENTITY)
    registry = Mock()
    registry.async_get.return_value = None
    monkeypatch.setattr(inspection.entity_registry, "async_get", lambda _: registry)
    assert inspection._registry_id(hass, ENTITY) is None


@pytest.mark.parametrize("cancel", [True, False])
async def test_late_fetches_keep_the_camera_slot_but_cannot_send(
    hass, still, monkeypatch, cancel
):
    monkeypatch.setattr(inspection, "CAMERA_FETCH_SECONDS", 0.02)
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(*args, **kwargs):
        started.set()
        await release.wait()
        return SimpleNamespace(content=_image())

    still.fetch.side_effect = delayed
    checks = [
        inspection.CameraInspection(hass, lambda: True, inspection.camera_tool(hass, EXPOSED)[1])
        for _ in range(2)
    ]
    first = asyncio.create_task(checks[0].acquire({"entity_id": ENTITY}))
    try:
        await started.wait()
        if cancel:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            assert await first is None
            assert checks[0].diagnostics["outcome"] == "camera_timeout"
        assert await checks[1].acquire({"entity_id": ENTITY}) is None
        assert checks[1].diagnostics["outcome"] == "camera_busy"
        still.fetch.assert_awaited_once()
    finally:
        late = list(hass.data[inspection._CAMERA_JOBS].values())
        release.set()
        await asyncio.gather(*late)
    assert not hass.data[inspection._CAMERA_JOBS]


@pytest.mark.parametrize("purge", ["clear", "disable"])
async def test_debug_preview_requires_current_camera_and_purges(hass, still, purge):
    entity, chat, _, _ = _agent(hass, [_calls(_camera_call()), _answer()])
    manager = debug.get_debug_manager(hass, "provider", "assistant")
    manager.configure(enabled=True, capture_camera_frames=True)
    with debug.request_debug_trace(entity, {}, None) as trace:
        await entity._async_handle_chat_log(
            chat, [], EXPOSED, camera_route_is_current=lambda: True
        )
    frame = trace.camera_frame
    view = debug_ui.DebugDownloadView(hass)
    request = {KEY_HASS_USER: still.user}
    args = (request, "provider", "assistant", trace.debug_id, "camera_preview")
    response = await view.get(*args)
    assert response.body == frame.data
    assert response.headers["Cache-Control"] == "no-store"
    still.user.permissions.check_entity.return_value = False
    with pytest.raises(web.HTTPNotFound):
        await view.get(*args)
    still.user.permissions.check_entity.return_value = True
    source, still.source = still.source, Mock(available=True, is_on=True)
    with pytest.raises(web.HTTPNotFound):
        await view.get(*args)
    still.source = source
    if purge == "clear":
        manager.clear()
    else:
        manager.configure(capture_camera_frames=False)
    assert trace.camera_frame is None
    trace.clear_camera_frame()
    expected = 0 if purge == "clear" else debug._retained_bytes(trace)
    resources = manager.status()["resources"]
    assert resources["retained_bytes"] == resources["integration_retained_bytes"] == expected
    manager.clear()
    assert manager.status()["resources"]["integration_retained_bytes"] == 0
    with pytest.raises(web.HTTPNotFound):
        await view.get(*args)


async def test_retained_frame_expires_independently_of_diagnostics(
    hass, still, monkeypatch
):
    checker = inspection.CameraInspection(hass, lambda: True, inspection.camera_tool(hass, EXPOSED)[1])
    frame = await checker.acquire({"entity_id": ENTITY})
    assert frame is not None
    monkeypatch.setattr(debug, "DEBUG_CAMERA_FRAME_TTL", 0)
    manager = debug.DebugManager()
    manager.configure(enabled=True, capture_camera_frames=True)
    trace = manager.begin(
        entry_id="test",
        subentry_id="camera",
        user_input={},
        incoming_conversation_id=None,
    )
    trace.retain_camera_frame(frame)
    manager.finish(trace, successful=True)
    assert trace.camera_frame is frame
    charged = manager.status()["resources"]["retained_bytes"]
    await asyncio.sleep(0.001)
    assert trace.camera_frame is None
    assert manager.get_capture(trace.debug_id) is trace
    assert trace._retained_size == debug._retained_bytes(trace) < charged
    resources = manager.status()["resources"]
    assert resources["retained_bytes"] == resources["integration_retained_bytes"] == trace._retained_size
    manager.clear()
    assert manager.status()["resources"]["integration_retained_bytes"] == 0


async def test_http_export_explicit_and_server_authorized(
    hass, still, monkeypatch, request
):
    revoke_after_write = False
    written = []

    class DownloadResponse:
        def __init__(self, *, headers):
            self.headers = headers
            self.chunks = []

        async def prepare(self, request):
            pass

        async def write(self, chunk):
            self.chunks.append(chunk)
            if revoke_after_write:
                written.append(chunk)
                still.user.permissions.check_entity.return_value = False

        async def write_eof(self):
            pass

    monkeypatch.setattr(debug_ui.web, "StreamResponse", DownloadResponse)
    entity, chat, _, _ = _agent(hass, [_calls(_camera_call()), _answer()])
    manager = debug.get_debug_manager(hass, "provider", "assistant")
    manager.configure(enabled=True, capture_camera_frames=True)
    with debug.request_debug_trace(entity, {}, None) as trace:
        request.addfinalizer(trace.clear_camera_frame)
        await entity._async_handle_chat_log(
            chat, [], EXPOSED, camera_route_is_current=lambda: True
        )
    view = debug_ui.DebugDownloadView(hass)
    args = ({KEY_HASS_USER: still.user}, "provider", "assistant", trace.debug_id)
    normal = await view.get(*args)
    assert "camera_frame" not in json.loads(b"".join(normal.chunks))
    included = await view.get(*args, "with_camera_frame")
    payload = json.loads(b"".join(included.chunks))
    assert b64decode(payload["camera_frame"]["data"]) == trace.camera_frame.data
    # Revoke after the attachment headers have already been committed.
    from custom_components.extended_openai_conversation_responses import (
        debug_inspection,
    )

    with monkeypatch.context() as patch:
        patch.setattr(debug_inspection, "_CHUNK_BYTES", 128)
        revoke_after_write = True
        with pytest.raises(ConnectionResetError, match="Camera frame access changed"):
            await view.get(*args, "with_camera_frame")
        assert len(written) == 1
        assert hass.data[debug_ui._DOWNLOADS] == 0
        revoke_after_write = False
    with pytest.raises(web.HTTPNotFound) as denied:
        await view.get(*args, "with_camera_frame")
    assert "Uncheck" in denied.value.text
    assert hass.data[debug_ui._DOWNLOADS] == 0
    normal = await view.get(*args)
    assert "camera_frame" not in json.loads(b"".join(normal.chunks))


@pytest.mark.parametrize(
    "change", ["cleared", "demoted", "inactive", "removed", "camera_only"]
)
async def test_debug_page_rechecks_access_after_camera_lookup(hass, still, change):
    entity, chat, _, _ = _agent(hass, [_calls(_camera_call()), _answer()])
    manager = debug.get_debug_manager(hass, "provider", "assistant")
    manager.configure(enabled=True, capture_camera_frames=True)
    with debug.request_debug_trace(entity, {}, None) as trace:
        await entity._async_handle_chat_log(
            chat, [], EXPOSED, camera_route_is_current=lambda: True
        )
    assert trace.camera_frame is not None

    async def lookup(user_id):
        assert user_id == still.user.id
        if change == "cleared":
            manager.clear()
        elif change == "demoted":
            still.user.is_admin = False
        elif change == "inactive":
            still.user.is_active = False
        elif change == "removed":
            return None
        else:
            still.user.permissions.check_entity.return_value = False
        return still.user

    hass.auth.async_get_user.side_effect = lookup
    connection = Mock(user=still.user)
    try:
        await unwrap(debug_ui.websocket_request_debug)(
            hass,
            connection,
            {
                "id": 1,
                "entry_id": "provider",
                "subentry_id": "assistant",
                "debug_id": trace.debug_id,
                "action": "get",
            },
        )
        if change == "camera_only":
            result = connection.send_result.call_args.args[1]
            assert "trace" in result and "camera_frame_available" not in result
        else:
            connection.send_result.assert_not_called()
            connection.send_error.assert_called_once()
            assert connection.send_error.call_args.args[1] == (
                "invalid_request" if change == "cleared" else "unauthorized"
            )
    finally:
        manager.clear()


async def test_websocket_camera_links_require_current_frame_access(
    hass, still, monkeypatch, request
):
    entity, chat, _, _ = _agent(hass, [_calls(_camera_call()), _answer()])
    manager = debug.get_debug_manager(hass, "provider", "assistant")
    manager.configure(enabled=True, capture_camera_frames=True)
    with debug.request_debug_trace(entity, {}, None) as trace:
        request.addfinalizer(trace.clear_camera_frame)
        await entity._async_handle_chat_log(
            chat, [], EXPOSED, camera_route_is_current=lambda: True
        )
    monkeypatch.setattr(
        debug_ui, "async_sign_path", lambda _, path, *args, **kwargs: path
    )
    connection = Mock(user=still.user, refresh_token_id="refresh-token")
    handler = unwrap(debug_ui.websocket_request_debug)
    message = {
        "id": 1,
        "entry_id": "provider",
        "subentry_id": "assistant",
        "debug_id": trace.debug_id,
    }
    await handler(hass, connection, {**message, "action": "get"})
    assert connection.send_result.call_args.args[1]["camera_frame_available"] is True
    await handler(hass, connection, {**message, "action": "camera_preview"})
    assert connection.send_result.call_args.args[1]["path"].endswith("/camera_preview")
    await handler(
        hass,
        connection,
        {**message, "action": "download", "include_camera_frame": True},
    )
    assert connection.send_result.call_args.args[1]["path"].endswith(
        "/with_camera_frame"
    )
    still.user.permissions.check_entity.return_value = False
    await handler(hass, connection, {**message, "action": "camera_preview"})
    connection.send_error.assert_called_once_with(
        1, "invalid_request", "Camera frame is unavailable"
    )
    connection.send_result.reset_mock()
    await handler(hass, connection, {**message, "action": "download", "include_camera_frame": True})
    connection.send_result.assert_not_called()
    assert "Uncheck" in connection.send_error.call_args.args[2]
    await handler(hass, connection, {**message, "action": "download"})
    assert connection.send_result.call_args.args[1]["path"].endswith(trace.debug_id)


async def test_provider_rejection_never_leaks_or_retains_wire_image(
    hass, still, caplog
):
    entity, chat, create, sdk = _agent(hass, [])

    async def dispatch(**kwargs):
        if create.await_count == 1:
            return _calls(_camera_call())
        raise RuntimeError(_wire_json(kwargs))

    create.side_effect = dispatch
    manager = debug.get_debug_manager(hass, "provider", "assistant")
    manager.configure(enabled=True, capture_camera_frames=True)
    with (
        pytest.raises(
            HomeAssistantError, match="could not complete the camera inspection"
        ) as caught,
        debug.request_debug_trace(entity, {}, None) as trace,
    ):
        await entity._async_handle_chat_log(
            chat, [], EXPOSED, camera_route_is_current=lambda: True
        )
    assert "data:image/jpeg" not in str(caught.value)
    assert "data:image/jpeg" not in caplog.text
    assert "data:image/jpeg" not in json.dumps(trace.as_dict())
    assert trace.camera_frame is None
    sdk.with_options.assert_called_once_with(max_retries=0)
    assert create.await_count == 2


@pytest.mark.parametrize(
    ("status", "code", "guidance", "reauth"),
    [
        (None, None, "couldn't reach the AI service", False),
        (401, "invalid_api_key", "couldn't sign in", True),
        (403, "invalid_api_key", "doesn't have access", False),
        (404, "model_not_found", "could not complete the camera inspection", False),
        (429, "rate_limit_exceeded", "Please wait a moment", False),
        (429, "insufficient_quota", "account limit", False),
        (503, "model_not_found", "temporarily unavailable", False),
        (200, "invalid_api_key", "couldn't sign in", True),
        (200, "insufficient_quota", "account limit", False),
        (200, "rate_limit_exceeded", "Please wait a moment", False),
        (200, "unrecognized", "could not complete the camera inspection", False),
    ],
)
async def test_camera_failure_recovers_only_fixed_connection_guidance(
    hass, still, caplog, status, code, guidance, reauth
):
    """The provider can echo a whole wire image on dispatch or in a late event."""
    await _check_camera_failure(hass, caplog, status, code, guidance, reauth)


@pytest.mark.parametrize(
    ("code", "guidance", "reauth"),
    [
        ("invalid_api_key", "couldn't sign in", True),
        ("insufficient_quota", "account limit", False),
        ("unrecognized", "could not complete the camera inspection", False),
    ],
)
async def test_incomplete_camera_error_keeps_only_safe_guidance(
    hass, still, caplog, code, guidance, reauth
):
    """A contradictory cutoff must neither bypass recovery nor expose the frame."""
    await _check_camera_failure(hass, caplog, 200, code, guidance, reauth, incomplete=True)


async def _check_camera_failure(hass, caplog, status, code, guidance, reauth, *, incomplete=False):
    import httpx
    from openai import OpenAIError

    from custom_components.extended_openai_conversation_responses.provider_errors import (
        provider_authentication_rejected,
    )
    from custom_components.extended_openai_conversation_responses.runtime_failure_hardening import (
        _conversation_error_result,
    )
    from tests.test_openai_sdk_wire import (
        _Wire, _client, _close_client, _sse, _stream_response,
    )

    def reject(request):
        body = json.loads(request.content)
        output = next(item for item in body["input"] if item.get("type") == "function_call_output")
        image = output["output"][1]["image_url"]
        assert image.startswith("data:image/jpeg;base64,")
        if status is None:
            raise httpx.ReadTimeout("reflected-secret " + image, request=request)
        error = {"code": code, "message": "reflected-secret " + image, "param": image}
        if status != 200:
            return httpx.Response(status, json={"error": error}, request=request)
        terminal = "incomplete" if incomplete else "failed"
        response = {"status": terminal, "error": error, "id": "reflected-secret"}
        if incomplete:
            response["incomplete_details"] = {"reason": "max_output_tokens"}
        return _stream_response(_sse([{
            "type": f"response.{terminal}",
            "response": response,
        }]))(request)

    wire = _Wire([reject])
    client = _client(wire)
    entity, chat, create, sdk = _agent(hass, [_calls(_camera_call()), _answer()])
    entity.entry.async_start_reauth = Mock()
    entity._fire_conversation_finished = Mock()
    sdk.with_options.side_effect = client.with_options
    manager = debug.get_debug_manager(hass, "provider", "assistant")
    manager.configure(enabled=True, capture_camera_frames=False)
    try:
        with debug.request_debug_trace(entity, {}, None) as trace:
            with pytest.raises((OpenAIError, HomeAssistantError)) as caught:
                await entity._async_handle_chat_log(
                    chat, [], EXPOSED, camera_route_is_current=lambda: True
                )
            result = _conversation_error_result(
                entity, SimpleNamespace(language="en", conversation_id="camera"), chat, caught.value
            )
        speech = result.response.speech["plain"]["speech"]
        assert len(wire.requests) == 1
        sdk.with_options.assert_called_once_with(max_retries=0)
        assert trace.camera_frame is None
        assert provider_authentication_rejected(hass, entity.entry) is reauth
        chat.async_add_user_content(conversation.UserContent(content="Thanks"))
        await entity._async_handle_chat_log(chat, [], EXPOSED, camera_route_is_current=lambda: True)
        assert not provider_authentication_rejected(hass, entity.entry)
        assert len(wire.requests) == 1
        assert create.await_count == 2
        entity._execute_function_tool.assert_not_awaited()
        observed = " ".join((
            str(caught.value), speech, caplog.text, json.dumps(trace.as_dict()),
            b"".join(export_chunks(trace)).decode(), _wire_json(create.await_args.kwargs),
        ))
        assert "data:image/jpeg" not in observed and "reflected-secret" not in observed
        assert not hasattr(caught.value, "request") and not hasattr(caught.value, "response")
        assert guidance in speech
        assert entity.entry.async_start_reauth.call_count == int(reauth)
    finally:
        await _close_client(client)


@pytest.mark.parametrize("error", [asyncio.CancelledError, RuntimeError])
async def test_interrupted_capture_closes_call_before_propagating(
    hass, still, monkeypatch, error
):
    entity, chat, create, _ = _agent(hass, [_calls(_camera_call())])
    acquire = AsyncMock(side_effect=error())
    monkeypatch.setattr(inspection.CameraInspection, "acquire", acquire)
    with bind_active_ha_context(Context(user_id=still.user.id)), pytest.raises(error):
        await entity._async_handle_chat_log(
            chat, [WRITE_TOOL], EXPOSED, camera_route_is_current=lambda: True
        )
    acquire.assert_awaited_once()
    create.assert_awaited_once()
    results = [
        tool_result_data(c)
        for c in chat.content
        if getattr(c, "tool_call_id", None) == "inspect"
    ]
    assert len(results) == 1
    assert results[0]["result"]["status"] == "error"


@pytest.mark.parametrize("incomplete", [False, True])
async def test_camera_answer_with_reasoning_and_message_events(hass, still, incomplete):
    reasoning = SimpleNamespace(type="reasoning", id="rs_1", summary=[])
    text = "There is a parcel."
    message = SimpleNamespace(type="message", id="msg_1", role="assistant", content=[])
    done = SimpleNamespace(
        **{
            **vars(message),
            "content": [SimpleNamespace(type="output_text", text=text, annotations=[])],
        }
    )
    terminal = _completed_event()
    if incomplete:
        terminal.type = "response.incomplete"
        terminal.response.incomplete_details = SimpleNamespace(
            reason="max_output_tokens"
        )
    stream = FakeStream(
        [
            _event("response.output_item.added", output_index=0, item=reasoning),
            _event("response.output_item.done", output_index=0, item=reasoning),
            _event("response.output_item.added", output_index=1, item=message),
            _event(
                "response.output_text.delta",
                output_index=1,
                content_index=0,
                item_id=message.id,
                delta=text,
            ),
            _event("response.output_item.done", output_index=1, item=done),
            terminal,
        ]
    )
    entity, chat, create, _ = _agent(hass, [_calls(_camera_call()), stream])
    with bind_active_ha_context(Context(user_id=still.user.id)):
        turn = entity._async_handle_chat_log(
            chat, [WRITE_TOOL], EXPOSED, camera_route_is_current=lambda: True
        )
        if incomplete:
            with pytest.raises(
                HomeAssistantError, match="could not complete the camera inspection"
            ):
                await turn
        else:
            await turn
            assert chat.content[-1].content == text
    assert create.await_count == 2
    entity._execute_function_tool.assert_not_awaited()


async def test_cancelled_camera_send_is_not_retried_or_retained(hass, still, caplog):
    entity, chat, create, sdk = _agent(hass, [])
    sending = asyncio.Event()

    async def dispatch(**kwargs):
        if create.await_count == 1:
            return _calls(_camera_call())
        sending.set()
        await asyncio.Future()

    create.side_effect = dispatch
    manager = debug.get_debug_manager(hass, "provider", "assistant")
    manager.configure(enabled=True, capture_camera_frames=True)
    with debug.request_debug_trace(entity, {}, None) as trace:
        turn = asyncio.create_task(
            entity._async_handle_chat_log(
                chat, [], EXPOSED, camera_route_is_current=lambda: True
            )
        )
        try:
            async with asyncio.timeout(5):
                await sending.wait()
        finally:
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn
    assert create.await_count == 2
    sdk.with_options.assert_called_once_with(max_retries=0)
    assert trace.camera_frame is None
    exported = json.dumps(trace.as_dict())
    assert "send_cancelled" in exported
    assert "data:image/jpeg" not in exported + caplog.text


def test_debug_export_exact_chunk_boundary_has_no_empty_tail(monkeypatch):
    from custom_components.extended_openai_conversation_responses import (
        debug_inspection,
    )

    monkeypatch.setattr(debug_inspection, "_CHUNK_BYTES", 4)
    monkeypatch.setattr(
        debug_inspection, "_export_fragments", lambda *args: iter(["ab", "cdefg", "h"])
    )
    assert list(export_chunks(Mock())) == [b"abcd", b"efgh"]
