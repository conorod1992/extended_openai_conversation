"""Focused coverage for web function result handling."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from bs4 import BeautifulSoup
import pytest

from custom_components.extended_openai_conversation_responses.execution_outcomes import (
    execute_backend,
)
from custom_components.extended_openai_conversation_responses.functions import web
from custom_components.extended_openai_conversation_responses.public_errors import (
    InvalidScrapeSelector,
    SanitizedUnexpectedBackendError,
)
from homeassistant.const import CONF_ATTRIBUTE, CONF_VALUE_TEMPLATE


@pytest.mark.asyncio
async def test_rest_execute_preserves_none_without_rendering_value_template(
    hass,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not render a REST value template when the response has no value."""

    class FakeRestData:
        async def async_update(self, log_errors=True) -> None:
            pass

        def data_without_xml(self) -> None:
            return None

    monkeypatch.setattr(
        web, "get_rest_data", lambda hass, config, arguments: FakeRestData()
    )
    value_template = MagicMock()

    result = await web.RestFunction.execute(
        web.RestFunction.__new__(web.RestFunction),
        hass,
        {CONF_VALUE_TEMPLATE: value_template},
        {"query": "test"},
        None,
        [],
    )

    assert result is None
    value_template.async_render_with_possible_json_value.assert_not_called()


def test_render_value_exposes_parsed_value_json() -> None:
    """Expose parsed JSON alongside the original value to scrape templates."""
    value_template = MagicMock()
    value_template.async_render.return_value = "21"

    result = web._render_value(
        value_template,
        '{"temperature":21}',
        {"location": "Carlow"},
    )

    assert result == "21"
    value_template.async_render.assert_called_once_with(
        {
            "location": "Carlow",
            "value": '{"temperature":21}',
            "value_json": {"temperature": 21},
        },
        parse_result=False,
    )


def test_extract_value_handles_attribute_raw_text_and_normal_text() -> None:
    """Extract configured attributes, raw script content, and ordinary tag text."""
    data = BeautifulSoup(
        '<a id="link" href="/status">Status</a>'
        '<script id="payload">{"ok": true}</script>'
        '<div id="message">Hello <b>world</b></div>',
        "html.parser",
    )
    function = web.ScrapeFunction.__new__(web.ScrapeFunction)

    assert (
        function._extract_value(
            data,
            {web.scrape.const.CONF_SELECT: "#link", CONF_ATTRIBUTE: "href"},
        )
        == "/status"
    )
    assert (
        function._extract_value(
            data,
            {web.scrape.const.CONF_SELECT: "#payload"},
        )
        == '{"ok": true}'
    )
    assert (
        function._extract_value(
            data,
            {web.scrape.const.CONF_SELECT: "#message"},
        )
        == "Hello world"
    )

    assert (
        function._extract_value(
            data,
            {
                web.scrape.const.CONF_SELECT: ".item",
                web.scrape.const.CONF_INDEX: 1,
            },
        )
        is None
    )
    assert (
        function._extract_value(
            data,
            {
                web.scrape.const.CONF_SELECT: "#message",
                CONF_ATTRIBUTE: "href",
            },
        )
        is None
    )


async def test_scrape_selector_boundary(hass, monkeypatch, caplog):
    """Invalid syntax is actionable and private; other failures still propagate."""
    data = BeautifulSoup("<p>Available</p>", "html.parser")
    monkeypatch.setattr(web, "get_rest_data", lambda *_: None)
    monkeypatch.setattr(
        web.scrape.coordinator,
        "ScrapeCoordinator",
        lambda *_: SimpleNamespace(data=data, async_refresh=AsyncMock()),
    )
    function = web.ScrapeFunction()
    sensor = {web.scrape.const.CONF_SELECT: "[private-selector="}
    config = {"sensor": [sensor]}

    with pytest.raises(InvalidScrapeSelector, match="Invalid Scrape CSS selector") as err:
        await execute_backend(function, hass, config, {}, None, [])
    assert "private-selector" not in str(err.value)
    assert err.value.__suppress_context__
    assert "private-selector" not in caplog.text

    sensor[web.scrape.const.CONF_SELECT] = ".missing"
    assert await execute_backend(function, hass, config, {}, None, []) is None

    def failed_select(_selector):
        raise RuntimeError("Unexpected selector backend failure")

    monkeypatch.setattr(data, "select", failed_select)
    with pytest.raises(SanitizedUnexpectedBackendError):
        await execute_backend(function, hass, config, {}, None, [])


@pytest.mark.parametrize("kind", ["timeout", "disconnect"])
async def test_rest_execute_propagates_recorded_transport_failure(monkeypatch, kind):
    import aiohttp

    from homeassistant.exceptions import HomeAssistantError

    error = (
        TimeoutError("Timed out")
        if kind == "timeout"
        else aiohttp.ServerDisconnectedError("Disconnected")
    )

    class FailedRestData:
        last_exception = error

        async def async_update(self, log_errors=True):
            return None

        def data_without_xml(self):
            raise AssertionError(
                "Transport failure must be inspected before returning data"
            )

    monkeypatch.setattr(web, "get_rest_data", lambda *args: FailedRestData())
    with pytest.raises(HomeAssistantError, match="REST request failed") as caught:
        await web.RestFunction().execute(SimpleNamespace(), {}, {}, None, [])
    assert caught.value.__cause__ is error


@pytest.mark.asyncio
async def test_scrape_reports_missing_remote_data(monkeypatch):
    """A successful refresh with no parsed response remains an explicit error."""
    from homeassistant.exceptions import HomeAssistantError

    coordinator = SimpleNamespace(data=None, async_refresh=AsyncMock())
    monkeypatch.setattr(web, "get_rest_data", lambda *_args: object())
    monkeypatch.setattr(
        web.scrape.coordinator,
        "ScrapeCoordinator",
        MagicMock(return_value=coordinator),
    )

    with pytest.raises(
        HomeAssistantError, match="Remote scrape response is unavailable"
    ):
        await web.ScrapeFunction().execute(
            SimpleNamespace(), {"sensor": []}, {}, None, []
        )
    coordinator.async_refresh.assert_awaited_once()


async def test_scrape_uses_one_document_for_all_sensors(hass, monkeypatch):
    """Replacing the document during extraction cannot combine two readings."""
    coordinator = SimpleNamespace(
        data=BeautifulSoup("<b>North</b><i>12</i>", "html.parser"),
        async_refresh=AsyncMock(),
    )
    monkeypatch.setattr(web, "get_rest_data", lambda *_: None)
    monkeypatch.setattr(
        web.scrape.coordinator, "ScrapeCoordinator", lambda *_: coordinator
    )
    function = web.ScrapeFunction()
    original = function._async_update_from_rest_data

    async def extract(*args):
        value = await original(*args)
        coordinator.data = BeautifulSoup("<b>South</b><i>28</i>", "html.parser")
        return value

    monkeypatch.setattr(function, "_async_update_from_rest_data", extract)
    config = {
        "sensor": [
            {web.CONF_NAME: "site", web.scrape.const.CONF_SELECT: "b"},
            {web.CONF_NAME: "reading", web.scrape.const.CONF_SELECT: "i"},
        ],
        CONF_VALUE_TEMPLATE: web.Template("{{ site }} {{ reading }}", hass),
    }
    assert await execute_backend(function, hass, config, {}, None, []) == "North 12"
