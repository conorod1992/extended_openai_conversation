"""Check path resolution thread placement through normal Function Tool execution."""

import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
from threading import get_ident

import pytest

from custom_components.extended_openai_conversation_responses.functions.bash import (
    BashFunction,
)
from custom_components.extended_openai_conversation_responses.functions.file import (
    ReadFileFunction,
)
from custom_components.extended_openai_conversation_responses.functions.sqlite import (
    SqliteFunction,
)
from homeassistant.helpers.template import Template


@pytest.mark.parametrize("operation", ["file", "bash", "sqlite", "recorder"])
async def test_function_path_resolution_runs_off_loop(
    hass, monkeypatch, tmp_path, operation
):
    from types import SimpleNamespace

    from custom_components.extended_openai_conversation_responses.functions import (
        sqlite,
    )

    hass.async_add_executor_job.side_effect = asyncio.to_thread
    data = tmp_path / "reading.db"
    if operation in {"sqlite", "recorder"}:
        with closing(sqlite3.connect(data)) as connection, connection:
            connection.execute("CREATE TABLE readings (value TEXT)")
            connection.execute("INSERT INTO readings VALUES ('ready')")
    loop_thread = get_ident()
    resolutions = []
    real_resolve = Path.resolve

    def observe(path, *args, **kwargs):
        if path.is_relative_to(tmp_path):
            resolutions.append(get_ident())
        return real_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", observe)
    if operation == "file":
        function = ReadFileFunction()
        workspace = function.get_working_dir(hass)
        workspace.mkdir(exist_ok=True)
        (workspace / "reading.txt").write_text("ready", encoding="utf-8")
        result = await function.execute(
            hass, {"path": Template("reading.txt", hass)}, {}, None, []
        )
        assert result["content"] == "ready"
    elif operation == "bash":
        function = BashFunction()
        result = await function.execute(
            hass,
            {"command": Template("printf ready", hass), "allow_unsafe_shell": True},
            {},
            None,
            [],
        )
        assert result["stdout"] == "ready"
    else:
        function = SqliteFunction()
        config = {"query": "SELECT value FROM readings", "single": True}
        if operation == "sqlite":
            config["db_url"] = str(data)
        else:
            monkeypatch.setattr(
                sqlite.recorder,
                "get_instance",
                lambda _: SimpleNamespace(db_url=f"sqlite:///{data}"),
            )
        result = await function.execute(hass, config, {}, None, [])
        assert result == {"value": "ready"}
    assert resolutions and all(thread != loop_thread for thread in resolutions)
