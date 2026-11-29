"""Completeness, boundaries and failure isolation for private debug inspection."""

import json
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import make_mocked_request
import pytest

from custom_components.extended_openai_conversation_responses import debug
from custom_components.extended_openai_conversation_responses.const import DOMAIN
from custom_components.extended_openai_conversation_responses.debug_inspection import (
    export_chunks,
    inspect_capture,
)
from custom_components.extended_openai_conversation_responses.debug_management_projection import (
    debug_run_summaries,
    debug_trace_page,
)
from custom_components.extended_openai_conversation_responses.debug_ui import (
    KEY_HASS_USER,
    DebugDownloadView,
)
from custom_components.extended_openai_conversation_responses.management_result_limits import (
    MANAGEMENT_DEBUG_PAGE_CHARACTERS,
)


def _capture(manager):
    trace = manager.begin(
        entry_id="entry",
        subentry_id="agent",
        user_input={"text": "hello"},
        incoming_conversation_id=None,
    )
    text = '\\"\n🚀' * 18_000
    trace.system_prompt = trace.capture_value("system_prompt", text)
    request = trace.start_provider_request(
        "responses", (), {"model": "test", "input": text}
    )
    request.add_event({"type": "response.output_text.delta", "delta": text})
    manager.finish(trace, successful=True)
    return trace, text


def _entry(page, name):
    return next(item["index"] for item in page["entries"] if item["name"] == name)


def _text(trace, path, **kwargs):
    offset = 0
    values = []
    while offset is not None:
        page = inspect_capture(trace, path, offset, **kwargs)
        assert len(json.dumps(page).encode()) < 54_000
        values.append(page["text"])
        offset = page["next_offset"]
    return "".join(values)


def test_inspection_pages_every_retained_character_including_individual_events():
    manager = debug.DebugManager()
    trace, text = _capture(manager)
    root = inspect_capture(trace, [], 0)
    assert _text(trace, [_entry(root, "system_prompt")]) == text

    provider = {"provider_index": 0}
    root = inspect_capture(trace, [], 0, **provider)
    path = [_entry(root, "response_events"), 0]
    event = inspect_capture(trace, path, 0, **provider)
    assert _text(trace, [*path, _entry(event, "delta")], **provider) == text
    page = debug_trace_page(manager, trace.debug_id, providers_only=True)
    assert "system_prompt" not in page and "result" not in page
    assert len(json.dumps(page).encode()) <= MANAGEMENT_DEBUG_PAGE_CHARACTERS


def test_full_export_reconstructs_retained_capture_with_fixed_chunk_size():
    manager = debug.DebugManager()
    trace, text = _capture(manager)
    chunks = list(export_chunks(trace, "2026.8.1", "2.52.0"))
    assert len(chunks) > 3 and max(map(len, chunks)) <= 32_768
    result = json.loads(b"".join(chunks))
    assert result["metadata"]["home_assistant_version"] == "2026.8.1"
    assert result["metadata"]["openai_sdk_version"] == "2.52.0"
    assert result["metadata"]["schema_version"] == 1
    assert result["run"]["system_prompt"] == text
    assert result["provider_requests"] == trace.as_dict()["provider_requests"]


def test_export_caps_chunks_when_an_escaped_key_and_value_use_surrogate_pairs():
    manager = debug.DebugManager()
    trace, _ = _capture(manager)
    key = "🚀" * 4096
    value = "🌍" * 9001
    trace.memory["unicode"] = {key: value}
    chunks = list(export_chunks(trace))
    assert all(0 < len(chunk) <= 32_768 for chunk in chunks)
    assert json.loads(b"".join(chunks))["run"]["memory"]["unicode"] == {key: value}


def test_malformed_run_does_not_prevent_list_read_or_clear(monkeypatch):
    manager = debug.DebugManager()
    good, _ = _capture(manager)
    bad, _ = _capture(manager)
    original = debug.DebugTrace.summary

    def summary(self):
        if self is bad:
            raise ValueError("private details")
        return original(self)

    monkeypatch.setattr(debug.DebugTrace, "summary", summary)
    broken, normal = debug_run_summaries(manager)
    assert broken == {
        "debug_id": bad.debug_id,
        "diagnostics_error": "run_summary_unreadable",
        "capture_incomplete": True,
    }
    assert normal["debug_id"] == good.debug_id
    assert debug_trace_page(manager, good.debug_id)["successful"]
    assert manager.clear() == 2


async def test_http_stream_checks_admin_and_returns_only_retained_runs(monkeypatch):
    class Download:
        def __init__(self, *, headers):
            self.headers = headers
            self.chunks = []

        async def prepare(self, request):
            assert request[KEY_HASS_USER].is_admin

        async def write(self, chunk):
            self.chunks.append(chunk)

        async def write_eof(self):
            assert self.chunks

    monkeypatch.setattr(web, "StreamResponse", Download)
    entry = SimpleNamespace(
        domain=DOMAIN,
        subentries={"agent": SimpleNamespace(subentry_type="conversation")},
    )
    hass = SimpleNamespace(
        data={}, config_entries=SimpleNamespace(async_get_entry=lambda _: entry)
    )
    manager = debug.get_debug_manager(hass, "entry", "agent")
    trace, text = _capture(manager)
    view = DebugDownloadView(hass)
    url = view.url.format(
        entry_id="entry", subentry_id="agent", debug_id=trace.debug_id
    )

    request = make_mocked_request("GET", url)
    request[KEY_HASS_USER] = SimpleNamespace(is_admin=False)
    with pytest.raises(web.HTTPForbidden):
        await view.get(request, "entry", "agent", trace.debug_id)
    request[KEY_HASS_USER].is_admin = True
    response = await view.get(request, "entry", "agent", trace.debug_id)
    assert response.headers["Cache-Control"] == "no-store"
    assert "attachment" in response.headers["Content-Disposition"]
    assert json.loads(b"".join(response.chunks))["run"]["system_prompt"] == text
    manager.clear()
    with pytest.raises(web.HTTPNotFound):
        await view.get(request, "entry", "agent", trace.debug_id)
