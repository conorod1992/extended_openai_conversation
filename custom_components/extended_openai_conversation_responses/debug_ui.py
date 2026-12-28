"""Administrator API and frontend modules for opt-in full request debugging."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from urllib.parse import quote

from aiohttp import web
import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.components.http.auth import async_sign_path
from homeassistant.components.http.const import KEY_HASS_USER
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .camera_inspection import CameraFrame, async_frame_readable
from .const import DOMAIN
from .debug import DebugManager, DebugTrace, get_debug_manager
from .debug_inspection import export_chunks, inspect_capture
from .debug_management_projection import debug_run_summaries, debug_trace_page
from .frontend_assets import async_register_frontend_assets
from .ha_permissions import verified_active
from .ha_schema import websocket_command as ha_websocket_command
from .management_result_limits import (
    MANAGEMENT_DEBUG_PROVIDER_PAGE_DEFAULT,
    MANAGEMENT_DEBUG_PROVIDER_PAGE_MAX,
)

DEBUG_WS_COMMAND = f"{DOMAIN}/request_debug"
_DEBUG_UI_SETUP = f"{DOMAIN}.request_debug_ui_setup"
_DOWNLOAD_ROOT = f"/api/{DOMAIN}/request_debug"
_DOWNLOADS = f"{DOMAIN}.active_debug_downloads"
_DOWNLOAD_LIMIT = 2
_CAMERA_PREVIEW = "camera_preview"
_WITH_CAMERA = "with_camera_frame"
_FRAME_UNAVAILABLE = (
    "Camera frame is unavailable. Uncheck Include camera frame to download "
    "the capture without it, or open a newer capture."
)


async def _visible_frame(
    hass: HomeAssistant,
    user: Any,
    trace: DebugTrace,
) -> CameraFrame | None:
    frame = trace.camera_frame
    if (
        frame is not None
        and user.is_admin
        and await async_frame_readable(hass, user.id, frame)
        and trace.camera_frame is frame
    ):
        return frame
    return None


def _agents(hass: HomeAssistant) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        for subentry in entry.subentries.values():
            if subentry.subentry_type != "conversation":
                continue
            result.append(
                {
                    "entry_id": entry.entry_id,
                    "subentry_id": subentry.subentry_id,
                    "title": subentry.title,
                }
            )
    return sorted(result, key=lambda item: item["title"].casefold())


def _manager(hass: HomeAssistant, msg: dict[str, Any]) -> DebugManager:
    entry_id = msg.get("entry_id")
    subentry_id = msg.get("subentry_id")
    if not isinstance(entry_id, str) or not isinstance(subentry_id, str):
        raise HomeAssistantError("entry_id and subentry_id are required")
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN:
        raise HomeAssistantError("Integration entry not found")
    subentry = entry.subentries.get(subentry_id)
    if subentry is None or subentry.subentry_type != "conversation":
        raise HomeAssistantError("Conversation agent not found")
    return get_debug_manager(hass, entry_id, subentry_id)


class DebugDownloadView(HomeAssistantView):
    """Stream an authenticated export from the current volatile capture."""

    url = f"{_DOWNLOAD_ROOT}/{{entry_id}}/{{subentry_id}}/{{debug_id}}"
    name = f"api:{DOMAIN}:request_debug"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self.extra_urls = [self.url + "/{mode:camera_preview|with_camera_frame}"]

    async def get(
        self,
        request: web.Request,
        entry_id: str,
        subentry_id: str,
        debug_id: str,
        mode: str | None = None,
    ) -> web.StreamResponse:
        user = request.get(KEY_HASS_USER)
        if user is None or not user.is_admin:
            raise web.HTTPForbidden()
        try:
            manager = _manager(
                self._hass, {"entry_id": entry_id, "subentry_id": subentry_id}
            )
        except HomeAssistantError:
            raise web.HTTPNotFound() from None
        trace = manager.get_capture(debug_id)
        if trace is None:
            raise web.HTTPNotFound()
        if mode == _CAMERA_PREVIEW:
            frame = await _visible_frame(self._hass, user, trace)
            if frame is None:
                raise web.HTTPNotFound()
            return web.Response(
                body=frame.data,
                content_type="image/jpeg",
                headers={
                    "Cache-Control": "no-store",
                    "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff",
                },
            )
        active = self._hass.data.get(_DOWNLOADS, 0)
        if active >= _DOWNLOAD_LIMIT:
            raise web.HTTPTooManyRequests()
        self._hass.data[_DOWNLOADS] = active + 1
        try:
            response = web.StreamResponse(
                headers={
                    "Content-Type": "application/json",
                    "Content-Disposition": f'attachment; filename="request-debug-{trace.debug_id}.json"',
                    "Cache-Control": "no-store",
                    "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff",
                }
            )
            async with asyncio.timeout(45):
                frame = None
                if mode == _WITH_CAMERA:
                    frame = await _visible_frame(self._hass, user, trace)
                    if frame is None:
                        # Fail before committing a 200 response or attachment.
                        raise web.HTTPNotFound(
                            text=_FRAME_UNAVAILABLE,
                            headers={"Cache-Control": "no-store"},
                        )
                await response.prepare(request)
                for chunk in export_chunks(trace, frame=frame):
                    if not user.is_admin or manager.get_capture(debug_id) is not trace:
                        # Clearing and eviction revoke a private download in progress.
                        raise ConnectionResetError(
                            "Debug capture is no longer retained"
                        )
                    if (
                        frame is not None
                        and await _visible_frame(self._hass, user, trace) is not frame
                    ):
                        raise ConnectionResetError("Camera frame access changed")
                    await response.write(chunk)
                    await asyncio.sleep(0)
                await response.write_eof()
            return response
        finally:
            self._hass.data[_DOWNLOADS] -= 1


@ha_websocket_command(
    {
        vol.Required("type"): DEBUG_WS_COMMAND,
        vol.Required("action"): str,
        vol.Optional("entry_id"): str,
        vol.Optional("subentry_id"): str,
        vol.Optional("debug_id"): str,
        vol.Optional("enabled"): bool,
        vol.Optional("capture_camera_frames"): bool,
        vol.Optional("include_camera_frame"): bool,
        vol.Optional("limit"): int,
        vol.Optional("provider_offset"): int,
        vol.Optional("provider_limit"): int,
        vol.Optional("confirm"): bool,
        vol.Optional("scope"): vol.In(("combined", "providers")),
        vol.Optional("path"): vol.All(
            vol.Length(max=32), [vol.All(int, vol.Range(min=0))]
        ),
        vol.Optional("offset"): vol.All(int, vol.Range(min=0)),
        vol.Optional("provider_index"): vol.All(int, vol.Range(min=0)),
        vol.Optional("key"): bool,
    }
)
@websocket_api.async_response
async def websocket_request_debug(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Serve bounded request-debug data to administrators only."""
    if not connection.user.is_admin:
        connection.send_error(msg["id"], "unauthorized", "Administrator required")
        return
    try:
        action = msg["action"]
        if action == "agents":
            result: Any = {"agents": _agents(hass)}
        else:
            manager = _manager(hass, msg)
            if action == "status":
                result = manager.status()
            elif action == "configure":
                manager.configure(
                    enabled=msg.get("enabled"),
                    limit=msg.get("limit"),
                    capture_camera_frames=msg.get("capture_camera_frames"),
                )
                result = manager.status()
            elif action == "runs":
                result = {"runs": debug_run_summaries(manager), **manager.status()}
            elif action == "get":
                debug_id = msg.get("debug_id")
                if not isinstance(debug_id, str):
                    raise HomeAssistantError("debug_id is required")
                # Camera authorization can yield. Project the page only after
                # that wait so clearing or evicting the run revokes this read.
                capture = manager.get_capture(debug_id)
                frame = None
                if capture is not None and capture.camera_frame is not None:
                    frame = await _visible_frame(hass, connection.user, capture)
                    if frame is None:
                        # Camera READ denial alone still permits the text page.
                        # A missing or demoted administrator cannot read either.
                        user = await hass.auth.async_get_user(connection.user.id)
                        if (
                            user is None
                            or not verified_active(user)
                            or not user.is_admin
                        ):
                            connection.send_error(
                                msg["id"], "unauthorized", "Administrator required"
                            )
                            return
                page = debug_trace_page(
                    manager,
                    debug_id,
                    provider_offset=max(0, int(msg.get("provider_offset", 0))),
                    provider_limit=max(
                        1,
                        min(
                            int(
                                msg.get(
                                    "provider_limit",
                                    MANAGEMENT_DEBUG_PROVIDER_PAGE_DEFAULT,
                                )
                            ),
                            MANAGEMENT_DEBUG_PROVIDER_PAGE_MAX,
                        ),
                    ),
                    providers_only=msg.get("scope") == "providers",
                )
                if page is None:
                    raise HomeAssistantError("Debug run not found")
                # Do not duplicate the projected trace as a second serialized
                # copy. The frontend serializes exactly the visible bounded page.
                result = {"trace": page}
                if frame is not None:
                    result["camera_frame_available"] = True
            elif action in ("inspect", "download", "camera_preview"):
                debug_id = msg.get("debug_id")
                trace = (
                    manager.get_capture(debug_id) if isinstance(debug_id, str) else None
                )
                if trace is None:
                    raise HomeAssistantError("Debug run not found")
                if action == "inspect":
                    result = inspect_capture(
                        trace,
                        msg.get("path", []),
                        msg.get("offset", 0),
                        provider_index=msg.get("provider_index"),
                        key=msg.get("key", False),
                    )
                else:
                    refresh_token_id = getattr(connection, "refresh_token_id", None)
                    if not refresh_token_id:
                        raise HomeAssistantError(
                            "An authenticated Home Assistant session is required"
                        )
                    parts = (trace.entry_id, trace.subentry_id, trace.debug_id)
                    path = f"{_DOWNLOAD_ROOT}/" + "/".join(
                        quote(part, safe="") for part in parts
                    )
                    if action == _CAMERA_PREVIEW or msg.get("include_camera_frame"):
                        frame = await _visible_frame(hass, connection.user, trace)
                        if frame is not None:
                            path += "/" + (
                                _CAMERA_PREVIEW
                                if action == _CAMERA_PREVIEW
                                else _WITH_CAMERA
                            )
                        else:
                            raise HomeAssistantError(
                                "Camera frame is unavailable"
                                if action == _CAMERA_PREVIEW
                                else _FRAME_UNAVAILABLE
                            )
                    result = {
                        "path": async_sign_path(
                            hass,
                            path,
                            timedelta(seconds=45),
                            refresh_token_id=refresh_token_id,
                        )
                    }
            elif action == "clear":
                if msg.get("confirm") is not True:
                    raise HomeAssistantError("Explicit confirmation is required")
                result = {"deleted": manager.clear(), **manager.status()}
            else:
                raise HomeAssistantError(f"Unknown debug action: {action}")
    except (HomeAssistantError, RuntimeError, ValueError) as err:
        connection.send_error(msg["id"], "invalid_request", str(err))
        return
    connection.send_result(msg["id"], result)


async def async_setup_debug_ui(hass: HomeAssistant) -> None:
    """Register Request Debug against the shared bundled production assets."""
    setup_key = _DEBUG_UI_SETUP
    if hass.data.get(setup_key):
        return

    static_key = f"{setup_key}.static_paths"
    websocket_key = f"{setup_key}.websocket"
    download_key = f"{setup_key}.download"

    if not hass.data.get(websocket_key):
        websocket_api.async_register_command(hass, websocket_request_debug)
        hass.data[websocket_key] = True
    register_view = getattr(getattr(hass, "http", None), "register_view", None)
    if not hass.data.get(download_key) and callable(register_view):
        register_view(DebugDownloadView(hass))
        hass.data[download_key] = True
    if not hass.data.get(static_key):
        await async_register_frontend_assets(hass)
        hass.data[static_key] = True

    hass.data[setup_key] = True
