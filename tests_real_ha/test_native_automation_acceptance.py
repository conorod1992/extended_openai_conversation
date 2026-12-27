"""A native automation tool must survive genuine HA validation and reload."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from pytest_homeassistant_custom_component.common import MockUser
import voluptuous as vol
import yaml

from custom_components.extended_openai_conversation_responses.const import (
    CONF_FUNCTION_TOOLS,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    tool_result_data,
    tool_result_has_execution_error,
)
from custom_components.extended_openai_conversation_responses.public_errors import (
    AutomationValidationError,
)
from homeassistant.components import conversation
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component
from homeassistant.util.yaml import Secrets, load_yaml
from tests_real_ha.test_acceptance_lifecycle import _make_entry, _setup_entry

_TOOL = {
    "spec": {
        "name": "acceptance_add_automation",
        "description": "Create one real Home Assistant automation.",
        "parameters": {
            "type": "object",
            "properties": {"automation_config": {"type": "string"}},
            "required": ["automation_config"],
        },
    },
    "function": {"type": "native", "name": "add_automation"},
    "enabled": True,
}


def _automation(alias: str, event: str, marker: str) -> dict:
    return {
        "alias": alias,
        "triggers": [{"trigger": "event", "event_type": event}],
        "actions": [{"action": "acceptance_probe.record", "data": {"marker": marker}}],
    }


async def _call_tool(hass, agent, user, automation_config: str, *, expect_error=False):
    from custom_components.extended_openai_conversation_responses.agent_config import (
        configured_function_tools_from_data,
    )

    tool = next(
        item
        for item in configured_function_tools_from_data(agent.subentry.data)
        if item["spec"]["name"] == _TOOL["spec"]["name"]
    )
    result = await agent._execute_function_tool(
        tool,
        llm.ToolInput(
            id="automation-acceptance-call",
            tool_name=_TOOL["spec"]["name"],
            tool_args={"automation_config": automation_config},
            external=True,
        ),
        SimpleNamespace(context=Context(user_id=user.id), device_id=None),
        [],
    )
    assert tool_result_has_execution_error(result) is expect_error
    return tool_result_data(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("symlinked", [False, True])
@pytest.mark.parametrize("use_secret", [False, True])
async def test_native_add_automation_validates_reloads_and_triggers_once(
    hass: HomeAssistant,
    symlinked: bool,
    use_secret: bool,
) -> None:
    config_dir = hass.config.config_dir
    from pathlib import Path

    automation_file = Path(config_dir) / "automations.yaml"
    configuration_file = Path(config_dir) / "configuration.yaml"
    original = _automation(
        "Existing acceptance", "existing_acceptance_event", "existing"
    )
    automation_target = automation_file
    if symlinked:
        automation_target = Path(config_dir) / "shared" / "automations.yaml"
        automation_target.parent.mkdir()
        automation_file.symlink_to(automation_target.relative_to(config_dir))
    automation_target.write_text(yaml.safe_dump([original]), encoding="utf-8")
    configuration_file.write_text(
        "automation: !include automations.yaml\n", encoding="utf-8"
    )
    if use_secret:
        (Path(config_dir) / "secrets.yaml").write_text(
            "automation_marker: new\n", encoding="utf-8"
        )
        if symlinked:
            (automation_target.parent / "secrets.yaml").write_text(
                "automation_marker: wrong-resolution-scope\n", encoding="utf-8"
            )

    calls: list[str] = []

    async def record(call) -> None:
        calls.append(call.data["marker"])

    hass.services.async_register("acceptance_probe", "record", record)
    assert await async_setup_component(hass, "automation", {"automation": [original]})
    await hass.async_block_till_done()

    entry = _make_entry(
        "Automation Tool Acceptance",
        include_ai_task=False,
        conversation_options={CONF_FUNCTION_TOOLS: yaml.safe_dump([_TOOL])},
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None
    user = MockUser(id="automation-acceptance-admin", is_owner=True)
    user.add_to_hass(hass)

    hass.bus.async_fire("existing_acceptance_event")
    await hass.async_block_till_done()
    assert calls == ["existing"]

    added = _automation("New acceptance", "new_acceptance_event", "new")
    source = yaml.safe_dump(added)
    if use_secret:
        source = source.replace("marker: new", "marker: !secret automation_marker")
    result = await _call_tool(hass, agent, user, source)
    assert result == {"result": "Success"}
    assert automation_file.is_symlink() is symlinked
    assert automation_target.read_bytes() == automation_file.read_bytes()
    if use_secret:
        assert "!secret" in automation_file.read_text(encoding="utf-8")
    saved = await hass.async_add_executor_job(
        load_yaml, automation_file, Secrets(Path(config_dir))
    )
    assert [item["alias"] for item in saved] == [
        "Existing acceptance",
        "New acceptance",
    ]
    hass.bus.async_fire("new_acceptance_event")
    hass.bus.async_fire("existing_acceptance_event")
    await hass.async_block_till_done()
    assert calls == ["existing", "new", "existing"]

    await hass.services.async_call("automation", "reload", blocking=True)
    hass.bus.async_fire("new_acceptance_event")
    await hass.async_block_till_done()
    assert calls == ["existing", "new", "existing", "new"]

    before_invalid = automation_file.read_bytes()
    invalid = {
        "alias": "Invalid acceptance",
        "triggers": [{"trigger": "event"}],
        "actions": added["actions"],
    }
    rejected = await _call_tool(
        hass, agent, user, yaml.safe_dump(invalid), expect_error=True
    )
    assert rejected == {
        "result": {"status": "error", "error": str(AutomationValidationError())}
    }
    assert automation_file.read_bytes() == before_invalid
    hass.bus.async_fire("new_acceptance_event")
    hass.bus.async_fire("existing_acceptance_event")
    await hass.async_block_till_done()
    assert calls == ["existing", "new", "existing", "new", "new", "existing"]


@pytest.mark.parametrize("line_endings", ["crlf", "mixed"])
async def test_failed_native_automation_reload_restores_original_bytes(hass, monkeypatch, line_endings):
    from pathlib import Path
    from custom_components.extended_openai_conversation_responses.function_execution import (
        propagate_function_execution_errors,
    )
    from homeassistant.exceptions import HomeAssistantError

    original = _automation("Original", "audit_original", "original")
    lines = yaml.safe_dump([original]).encode().splitlines()
    before = b"".join(
        line + (b"\r\n" if line_endings == "crlf" or index % 2 == 0 else b"\n")
        for index, line in enumerate(lines)
    )
    path = Path(hass.config.path("automations.yaml"))
    path.write_bytes(before)
    Path(hass.config.path("configuration.yaml")).write_text(
        "automation: !include automations.yaml\n", encoding="utf-8"
    )
    hass.services.async_register("acceptance_probe", "record", lambda call: None)
    assert await async_setup_component(hass, "automation", {"automation": [original]})
    entry = _make_entry(
        include_ai_task=False,
        conversation_options={CONF_FUNCTION_TOOLS: yaml.safe_dump([_TOOL])},
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    user = MockUser(is_owner=True).add_to_hass(hass)
    real_call = type(hass.services).async_call
    reloads = 0

    async def fail_first_reload(registry, domain, service, *args, **kwargs):
        nonlocal reloads
        if domain == "automation" and service == "reload":
            reloads += 1
            if reloads == 1:
                assert b"New automation" in path.read_bytes()
                raise HomeAssistantError("controlled reload failure")
        return await real_call(registry, domain, service, *args, **kwargs)

    monkeypatch.setattr(type(hass.services), "async_call", fail_first_reload)
    with propagate_function_execution_errors(), pytest.raises(HomeAssistantError, match="Function execution failed"):
        await _call_tool(hass, agent, user, yaml.safe_dump(_automation("New automation", "audit_new", "new")))
    assert reloads == 2
    assert path.read_bytes() == before


@pytest.mark.parametrize("phase", ["replace", "reload", "rollback"])
async def test_cancelled_native_automation_retains_ownership_until_settled(
    hass, monkeypatch, phase
):
    """Real executor, YAML validation and reload retain a cancelled transaction."""
    import asyncio
    from pathlib import Path
    import threading

    from custom_components.extended_openai_conversation_responses.functions import (
        native,
    )
    from homeassistant.exceptions import HomeAssistantError
    from tests.lock_probe import LockProbe

    path = Path(hass.config.config_dir) / "automations.yaml"
    original = _automation("Original", "audit_original", "original")
    path.write_text(yaml.safe_dump([original]), encoding="utf-8")
    Path(hass.config.config_dir, "configuration.yaml").write_text(
        "automation: !include automations.yaml\n", encoding="utf-8"
    )
    effects = []

    async def record(call):
        effects.append(call.data["marker"])

    hass.services.async_register("acceptance_probe", "record", record)
    assert await async_setup_component(hass, "automation", {"automation": [original]})
    entry = _make_entry(
        "Cancellation Automation",
        include_ai_task=False,
        conversation_options={CONF_FUNCTION_TOOLS: yaml.safe_dump([_TOOL])},
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    user = MockUser(id="automation-cancel-owner", is_owner=True)
    user.add_to_hass(hass)
    probe = LockProbe(asyncio.Lock())
    hass.data[native._AUTOMATION_WRITE_LOCK_KEY] = probe
    worker_entered = threading.Event()
    worker_release = threading.Event()
    reload_entered = asyncio.Event()
    reload_release = asyncio.Event()
    replace = native.os.replace
    replacements = 0

    def hold_replace(src, dst):
        nonlocal replacements
        if Path(dst) == path:
            replacements += 1
            if (phase == "replace" and replacements == 1) or (
                phase == "rollback" and replacements == 2
            ):
                worker_entered.set()
                assert worker_release.wait(15)
        return replace(src, dst)

    monkeypatch.setattr(native.os, "replace", hold_replace)
    real_call = type(hass.services).async_call
    reloads = 0

    async def hold_reload(registry, domain, service, *args, **kwargs):
        nonlocal reloads
        if domain == "automation" and service == "reload":
            reloads += 1
            if reloads == 1 and phase == "rollback":
                raise HomeAssistantError("controlled initial reload failure")
            if reloads == 1 and phase == "reload":
                reload_entered.set()
                await reload_release.wait()
        return await real_call(registry, domain, service, *args, **kwargs)

    monkeypatch.setattr(type(hass.services), "async_call", hold_reload)

    async def invoke(alias, event, marker):
        from custom_components.extended_openai_conversation_responses.function_execution import (
            propagate_function_execution_errors,
        )

        with propagate_function_execution_errors():
            return await _call_tool(
                hass, agent, user, yaml.safe_dump(_automation(alias, event, marker))
            )

    older = asyncio.create_task(invoke("Older", "audit_older", "older"))
    newer = None
    try:
        assert await probe.next_attempt() is older
        if phase == "reload":
            await asyncio.wait_for(reload_entered.wait(), 10)
        else:
            assert await asyncio.to_thread(worker_entered.wait, 10)
        older.cancel()
        newer = asyncio.create_task(invoke("Newer", "audit_newer", "newer"))
        assert await probe.next_attempt() is newer
        assert not newer.done()
        assert not older.done()
        older.cancel()  # repeated cancellation must not release transaction ownership
    finally:
        worker_release.set()
        reload_release.set()
        outcomes = await asyncio.gather(
            older, *([newer] if newer else []), return_exceptions=True
        )
    if phase == "rollback":
        # A settled native failure retains precedence over deferred cancellation.
        assert isinstance(outcomes[0], HomeAssistantError)
        assert str(outcomes[0]) == "Function execution failed. Check the tool configuration and permissions."
    else:
        assert isinstance(outcomes[0], asyncio.CancelledError)
    assert outcomes[1] == {"result": "Success"}
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    expected = (
        ["Original", "Newer"] if phase == "rollback" else ["Original", "Older", "Newer"]
    )
    assert [item["alias"] for item in saved] == expected
    hass.bus.async_fire("audit_original")
    hass.bus.async_fire("audit_older")
    hass.bus.async_fire("audit_newer")
    await hass.async_block_till_done()
    assert sorted(effects) == (
        ["newer", "original"] if phase == "rollback" else ["newer", "older", "original"]
    )
    from functools import partial
    import json
    import subprocess
    import sys

    child = await hass.async_add_executor_job(
        partial(
            subprocess.run,
            [
                sys.executable,
                str(Path(__file__).with_name("automation_fresh_process.py")),
                str(path),
                str(Path(hass.config.config_dir) / "fresh-process"),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    )
    assert child.returncode == 0, child.stderr[-5000:]
    fresh = next(
        line
        for line in child.stdout.splitlines()
        if line.startswith("AUTOMATION_RECOVERY_PROBE=")
    )
    assert json.loads(fresh.split("=", 1)[1]) == sorted(effects)

    # Prove a fresh native load reads the settled file and both surviving entries.
    await hass.services.async_call("automation", "reload", blocking=True)
    effects.clear()
    hass.bus.async_fire("audit_newer")
    await hass.async_block_till_done()
    assert effects == ["newer"]


async def test_native_script_consumes_real_eoai_process_service_response(
    hass, monkeypatch
):
    """A native HA script can consume EOAI's registered response service end to end."""
    from custom_components.extended_openai_conversation_responses.const import (
        API_MODE_CHAT_COMPLETIONS,
        CONF_API_MODE,
        CONF_CHAT_MODEL,
        DOMAIN,
        SERVICE_PROCESS,
    )
    from homeassistant.helpers import entity_registry as er
    from tests_real_ha.test_provider_wire_e2e import (
        _chat_sse_text,
        _install_wire,
    )

    entry = _make_entry(
        "Native Process Service",
        include_ai_task=False,
        conversation_options={
            CONF_API_MODE: API_MODE_CHAT_COMPLETIONS,
            CONF_CHAT_MODEL: "gpt-5.6",
            "reasoning_effort": "none",
        },
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    assert agent is not None and agent.entity_id is not None

    wire = _install_wire(
        monkeypatch,
        agent,
        [_chat_sse_text("SERVICE_AUTOMATION_RESULT")],
    )
    effects = []

    async def record(call):
        effects.append(
            (
                call.data["response"],
                call.data["conversation_id"],
                call.context.user_id,
            )
        )

    hass.services.async_register(
        "acceptance_probe",
        "record_response",
        record,
        schema=vol.Schema(
            {
                vol.Required("response"): str,
                vol.Required("conversation_id"): str,
            }
        ),
    )
    owner = MockUser(id="native-process-service-owner", is_owner=True)
    owner.add_to_hass(hass)

    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "eoai_process_response_journey": {
                    "sequence": [
                        {
                            "action": f"{DOMAIN}.{SERVICE_PROCESS}",
                            "data": {
                                "text": "SERVICE_AUTOMATION_MARKER",
                                "agent_id": agent.entity_id,
                                "language": "en-IE",
                            },
                            "response_variable": "eoai_result",
                        },
                        {
                            "action": "acceptance_probe.record_response",
                            "data": {
                                "response": "{{ eoai_result.response }}",
                                "conversation_id": "{{ eoai_result.conversation_id }}",
                            },
                        },
                    ]
                }
            }
        },
    )
    await hass.services.async_call(
        "script",
        "eoai_process_response_journey",
        blocking=True,
        context=Context(user_id=owner.id),
    )
    await hass.async_block_till_done()

    assert len(effects) == 1
    assert effects[0][0] == "SERVICE_AUTOMATION_RESULT"
    assert effects[0][1]
    assert effects[0][2] == owner.id
    assert len(wire.requests) == 1
    body = wire.requests[0]["body"]
    assert "SERVICE_AUTOMATION_MARKER" in str(body)
    assert (
        len(
            [
                row
                for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
                if row.domain == "conversation"
            ]
        )
        == 1
    )


def test_crash_between_automation_replace_and_reload_preserves_original(tmp_path):
    """Stop the writer immediately after the rename, before Python cleanup."""
    import os
    from pathlib import Path
    import subprocess
    import sys

    path = tmp_path / "automations.yaml"
    original = b"# keep\r\n- id: existing\r\n  alias: Existing\r\n"
    path.write_bytes(original)
    path.chmod(0o600)
    child = """
from pathlib import Path
import os
import sys
from custom_components.extended_openai_conversation_responses.functions import native

path = Path(sys.argv[1])
replace = os.replace

def replace_and_exit(source, target):
    replace(source, target)
    os._exit(47)

native.os.replace = replace_and_exit
native._append_automation_atomic(
    path, {"id": "staged", "alias": "Staged"}, path.with_name(".eoai-recovery-test")
)
"""
    result = subprocess.run(
        [sys.executable, "-c", child, str(path.resolve())],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 47, result.stderr
    (recovery,) = tmp_path.glob(".eoai-recovery-*")
    assert recovery.read_bytes() == original
    assert path.read_bytes().startswith(original)
    assert [item["id"] for item in yaml.safe_load(path.read_bytes())] == [
        "existing",
        "staged",
    ]
    assert not list(tmp_path.glob(".*.tmp-*"))
    if os.name == "posix":
        assert recovery.stat().st_mode & 0o777 == path.stat().st_mode & 0o777 == 0o600


async def test_native_editor_preserves_legacy_keys_and_initially_disabled_state(
    hass, caplog
):
    """Match HA's editor, then check the saved YAML, live entity and secret failure."""
    from pathlib import Path
    from custom_components.extended_openai_conversation_responses.function_execution import (
        propagate_function_execution_errors,
    )
    from homeassistant.components.automation import config as editor

    path = Path(hass.config.path("automations.yaml"))
    path.write_text("[]\n", encoding="utf-8")
    Path(hass.config.path("configuration.yaml")).write_text(
        "automation: !include automations.yaml\n", encoding="utf-8"
    )
    effects = []

    async def record(call):
        effects.append(call.data["marker"])

    hass.services.async_register("acceptance_probe", "record", record)
    assert await async_setup_component(hass, "automation", {"automation": []})
    entry = _make_entry(
        include_ai_task=False,
        conversation_options={CONF_FUNCTION_TOOLS: yaml.safe_dump([_TOOL])},
    )
    await _setup_entry(hass, entry)
    agent = conversation.async_get_agent(hass, entry.entry_id)
    user = MockUser(is_owner=True).add_to_hass(hass)
    proposal = {
        "alias": "Editor parity",
        "initial_state": False,
        "trigger": [{"platform": "event", "event_type": "editor_check"}],
        "action": [{"service": "acceptance_probe.record", "data": {"marker": "once"}}],
    }
    source = yaml.safe_dump(proposal)
    direct = await editor.async_validate_config_item(
        hass, config_key="direct", config={"id": "direct", **yaml.safe_load(source)}
    )
    assert direct.validation_status is editor.ValidationStatus.OK
    assert await _call_tool(hass, agent, user, source) == {"result": "Success"}
    saved = load_yaml(path)
    assert len(saved) == 1 and saved[0].pop("id") != "direct"
    assert saved == [proposal]
    assert hass.states.is_state("automation.editor_parity", "off")
    hass.bus.async_fire("editor_check")
    await hass.async_block_till_done()
    assert effects == []
    await hass.services.async_call(
        "automation",
        "turn_on",
        {"entity_id": "automation.editor_parity"},
        blocking=True,
    )
    hass.bus.async_fire("editor_check")
    await hass.async_block_till_done()
    assert effects == ["once"]

    original = path.read_bytes()
    marker = "fixture-secret-not-a-service"
    Path(hass.config.path("secrets.yaml")).write_text(
        f"invalid_service: {marker}\n", encoding="utf-8"
    )
    invalid = source.replace("acceptance_probe.record", "!secret invalid_service")
    with (
        propagate_function_execution_errors(),
        pytest.raises(AutomationValidationError) as err,
    ):
        await _call_tool(hass, agent, user, invalid)
    assert marker not in str(err.value)
    assert marker not in caplog.text
    assert path.read_bytes() == original
    assert hass.states.is_state("automation.editor_parity", "on")
    assert effects == ["once"]
