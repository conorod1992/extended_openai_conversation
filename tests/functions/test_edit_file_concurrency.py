"""Regression tests for edit_file read-modify-write concurrency."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses.delayed_authorization import (
    bind_delayed_origin,
)
from custom_components.extended_openai_conversation_responses.delayed_tools import (
    DelayedExecutionContext,
)
from custom_components.extended_openai_conversation_responses.functions import (
    EditFileFunction,
    file as file_module,
)
from homeassistant.core import Context
from homeassistant.util import dt as dt_util
from tests.helpers import prepare_function_tool_from_yaml


@pytest.mark.parametrize("when", ["lock", "snapshot", "no_match", "unchanged"])
async def test_delayed_edit_rechecks_after_the_file_lock_and_snapshot(
    hass, tmp_path, monkeypatch, when
):
    """Revoke the caller during the actual per-path wait or executor read."""
    target = tmp_path / "extended_openai_conversation_responses" / "delayed.txt"
    target.write_text("unchanged")
    config = prepare_function_tool_from_yaml("edit_file_example.yaml", 0)["function"]
    user = SimpleNamespace(is_active=True)
    hass.auth.async_get_user.return_value = user
    delayed = DelayedExecutionContext(
        Context(user_id="caller"),
        None,
        "edit_file",
        dt_util.utcnow(),
        None,
        require_current_access=lambda: None,
    )
    lock = file_module._get_edit_lock(hass, target.resolve())
    waiting = asyncio.Event()
    acquire = lock.acquire
    executor = hass.async_add_executor_job
    reads = []

    async def observe_lock():
        waiting.set()
        return await acquire()

    async def observe_read(function, *args):
        result = await executor(function, *args)
        if function is file_module._read_text_bounded_snapshot:
            reads.append(args[0])
            if when in {"snapshot", "no_match"}:
                user.is_active = False
        return result

    monkeypatch.setattr(hass, "async_add_executor_job", observe_read)
    with bind_delayed_origin(delayed.async_require_active_user):
        async with lock:
            monkeypatch.setattr(lock, "acquire", observe_lock)
            task = asyncio.create_task(
                EditFileFunction().execute(
                    hass,
                    config,
                    {
                        "filename": target.name,
                        "old_text": "absent" if when == "no_match" else "unchanged",
                        "new_text": "updated",
                    },
                    delayed,
                    [],
                )
            )
            await asyncio.wait_for(waiting.wait(), timeout=5)
            if when == "lock":
                user.is_active = False
        result = await task
    assert reads == ([] if when == "lock" else [target.resolve()])
    if when == "unchanged":
        assert result["success"] is True
        assert target.read_text() == "updated"
    else:
        assert "no longer active" in result["error"]
        assert target.read_text() == "unchanged"


async def test_concurrent_edits_to_same_file_are_serialized(
    hass, exposed_entities, llm_context, tmp_path, monkeypatch
) -> None:
    """Two Function instances must not both edit the same stale file snapshot."""
    workdir = tmp_path / "extended_openai_conversation_responses"
    target = workdir / "concurrent.txt"
    target.write_text("alpha beta")
    function_config = prepare_function_tool_from_yaml("edit_file_example.yaml", 0)[
        "function"
    ]
    first = EditFileFunction()
    second = EditFileFunction()

    original_executor = hass.async_add_executor_job
    first_read_started = asyncio.Event()
    release_first_read = asyncio.Event()
    snapshot_reads = 0

    async def controlled_executor(function, *args):
        nonlocal snapshot_reads
        if function is file_module._read_text_bounded_snapshot:
            snapshot_reads += 1
            result = await original_executor(function, *args)
            if snapshot_reads == 1:
                first_read_started.set()
                await release_first_read.wait()
            return result
        return await original_executor(function, *args)

    monkeypatch.setattr(hass, "async_add_executor_job", controlled_executor)

    first_task = asyncio.create_task(
        first.execute(
            hass,
            function_config,
            {
                "filename": "concurrent.txt",
                "old_text": "alpha",
                "new_text": "ALPHA",
            },
            llm_context,
            exposed_entities,
        )
    )
    await first_read_started.wait()

    second_task = asyncio.create_task(
        second.execute(
            hass,
            function_config,
            {
                "filename": "concurrent.txt",
                "old_text": "beta",
                "new_text": "BETA",
            },
            llm_context,
            exposed_entities,
        )
    )
    await asyncio.sleep(0)

    # Without the shared canonical-path lock, the second edit reaches its read
    # while the first is paused and both build replacements from "alpha beta".
    assert snapshot_reads == 1

    release_first_read.set()
    first_result, second_result = await asyncio.gather(first_task, second_task)

    assert first_result["success"] is True
    assert second_result["success"] is True
    assert target.read_text() == "ALPHA BETA"


async def test_external_change_before_replace_returns_conflict(
    hass, exposed_entities, llm_context, tmp_path, monkeypatch
) -> None:
    """An out-of-band write after the read must not be silently overwritten."""
    workdir = tmp_path / "extended_openai_conversation_responses"
    target = workdir / "external-change.txt"
    target.write_text("original target")
    function_config = prepare_function_tool_from_yaml("edit_file_example.yaml", 0)[
        "function"
    ]
    function = EditFileFunction()

    original_executor = hass.async_add_executor_job
    injected_change = False

    async def controlled_executor(callable_, *args):
        nonlocal injected_change
        if callable_ is file_module._atomic_replace_text_if_unchanged:
            injected_change = True
            target.write_text("external writer won")
        return await original_executor(callable_, *args)

    monkeypatch.setattr(hass, "async_add_executor_job", controlled_executor)

    result = await function.execute(
        hass,
        function_config,
        {
            "filename": "external-change.txt",
            "old_text": "target",
            "new_text": "replacement",
        },
        llm_context,
        exposed_entities,
    )

    assert injected_change is True
    assert "error" in result
    assert "changed since it was read" in result["error"].lower()
    assert "retry" in result["error"].lower()
    assert target.read_text() == "external writer won"


def test_canonical_path_uses_one_shared_lock(hass, tmp_path) -> None:
    """Equivalent path spellings share one integration-level edit lock."""
    target = tmp_path / "same.txt"
    target.write_text("content")

    canonical = target.resolve()
    equivalent = target.parent / "." / target.name

    first = file_module._get_edit_lock(hass, canonical)
    second = file_module._get_edit_lock(hass, equivalent.resolve())

    assert first is second
