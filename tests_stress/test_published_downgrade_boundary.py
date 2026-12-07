"""A published payload must preserve opaque config and refuse newer formats."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys

_CHILD = "EOAI_DOWNGRADE_CHILD"
_COMPONENT = "DOWNGRADE_COMPONENT_DIR"
_DOCUMENT = "EOAI_DOWNGRADE_DOCUMENT"
_OPAQUE_FIELD = "future_agent_extension"
_OPAQUE_VALUE = {"min_reader": "develop"}


async def _older_release_child() -> None:
    # A fresh process imports only the staged tagged integration, never the
    # repository checkout's already-loaded module objects.
    import types

    component = Path(os.environ[_COMPONENT]).resolve()
    package = types.ModuleType("custom_components")
    package.__path__ = [str(component.parent)]
    sys.modules["custom_components"] = package
    from custom_components.extended_openai_conversation_responses import backup
    from homeassistant.core import HomeAssistant

    document_path = Path(os.environ[_DOCUMENT])
    document = json.loads(document_path.read_text(encoding="utf-8"))
    agent_id = document["agent"]["source_subentry_id"]
    # HA's template validator needs a HomeAssistant instance on the loop.
    hass = HomeAssistant(str(document_path.parent))
    try:
        prepared = await backup.async_inspect_backup(document, agent_id)
        assert prepared.config[_OPAQUE_FIELD] == _OPAQUE_VALUE

        future = {**document, "version": document["version"] + 1}
        try:
            await backup.async_inspect_backup(future, agent_id)
        except backup.BackupError as err:
            assert "newer unsupported backup format" in str(err), err
        else:
            raise AssertionError(
                "Published release silently accepted a newer backup format"
            )
    finally:
        await hass.async_stop()


if __name__ == "__main__" and os.environ.get(_CHILD):
    asyncio.run(_older_release_child())


async def test_current_export_is_rejected_by_published_older_release(
    hass,
    tmp_path,
    stress_trace,
) -> None:
    """Use a real export as the control and reject its future-version variant."""
    import subprocess

    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from custom_components.extended_openai_conversation_responses import backup
    from custom_components.extended_openai_conversation_responses.const import (
        CONF_SKIP_AUTHENTICATION,
        CONFIG_ENTRY_VERSION,
        DOMAIN,
    )
    from custom_components.extended_openai_conversation_responses.private_backup import (
        encode_document,
    )
    from homeassistant.const import CONF_API_KEY
    from tests_real_ha.process_harness import child_process_env
    from tests_stress.conftest import record

    component = os.environ.get(_COMPONENT)
    assert component, "Nightly persistence campaign must stage a published payload"
    assert (Path(component) / "manifest.json").is_file()
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Downgrade boundary",
        data={CONF_API_KEY: "sk-local", CONF_SKIP_AUTHENTICATION: True},
        version=CONFIG_ENTRY_VERSION,
        subentries_data=[
            {
                "data": {_OPAQUE_FIELD: _OPAQUE_VALUE},
                "subentry_type": "conversation",
                "title": "Downgrade agent",
                "unique_id": None,
            }
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    subentry = next(iter(entry.subentries.values()))
    snapshot = await backup.async_collect_backup_snapshot(hass, entry, subentry)
    exported = encode_document(snapshot)
    document = tmp_path / "current-backup.json"
    document.write_text(json.dumps(exported), encoding="utf-8")
    before = document.read_bytes()
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve())],
        env=child_process_env(
            __file__,
            {_CHILD: "1", _COMPONENT: component, _DOCUMENT: str(document)},
            working_directory=tmp_path,
        ),
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=90,
        check=False,
    )
    assert result.returncode == 0, (
        f"older payload failed unsafely:\n{result.stdout}\n{result.stderr}"
    )
    assert document.read_bytes() == before
    assert subentry.data[_OPAQUE_FIELD] == _OPAQUE_VALUE
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert next(iter(entry.subentries.values())).data[_OPAQUE_FIELD] == _OPAQUE_VALUE
    record(
        stress_trace,
        "published_downgrade_rejected",
        older_version=json.loads((Path(component) / "manifest.json").read_text())[
            "version"
        ],
        current_backup_version=exported["version"],
        rejected_backup_version=exported["version"] + 1,
    )
