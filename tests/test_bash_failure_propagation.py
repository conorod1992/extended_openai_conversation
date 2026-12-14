"""Real subprocess failures use the existing Bash execution contract."""

from contextlib import nullcontext
import os
import shlex
import subprocess
import sys

import pytest

from custom_components.extended_openai_conversation_responses.function_execution import (
    propagate_function_execution_errors,
)
from custom_components.extended_openai_conversation_responses.functions import (
    BashFunction,
)
from custom_components.extended_openai_conversation_responses.ha_tool_result_compat import (
    BackendExecutionFailure,
)
from homeassistant.exceptions import HomeAssistantError


@pytest.mark.parametrize("failure", ["timeout", "launch"])
@pytest.mark.parametrize("propagate", [False, True])
async def test_real_bash_failure_propagates_only_when_requested(
    hass, tmp_path, failure, propagate
):
    arguments = [sys.executable, "-c", "import time; time.sleep(2)"]
    command = (
        subprocess.list2cmdline(arguments) if os.name == "nt" else shlex.join(arguments)
    )
    function = BashFunction()
    config = function.validate_schema(
        {
            "type": "bash",
            "command": command,
            "allow_unsafe_shell": True,
            "restrict_to_workspace": False,
            "cwd": str(
                tmp_path if failure == "timeout" else tmp_path / "missing-directory"
            ),
        }
    )
    with propagate_function_execution_errors() if propagate else nullcontext():
        if failure == "timeout":
            from custom_components.extended_openai_conversation_responses.exceptions import (
                EffectOutcomeUnknown,
            )

            with pytest.raises(EffectOutcomeUnknown, match="Command timed out after 0.2 seconds"):
                await function.execute(hass, config, {"timeout": 0.2}, None, [])
            return
        if propagate:
            with pytest.raises(HomeAssistantError) as raised:
                await function.execute(hass, config, {"timeout": 0.2}, None, [])
            message = str(raised.value)
            if failure == "launch":
                assert isinstance(raised.value.__cause__, OSError)
        else:
            result = await function.execute(hass, config, {"timeout": 0.2}, None, [])
            assert isinstance(result, BackendExecutionFailure)
            assert set(result) == {"error"}
            message = result["error"]
    assert not (tmp_path / "missing-directory").exists()
    assert message and "Command timed out" not in message
@pytest.mark.parametrize("exit_code", [None, 7])
async def test_bash_effect_timeout_and_nonzero_exit_classification(
    hass, tmp_path, exit_code
):
    from types import SimpleNamespace

    from custom_components.extended_openai_conversation_responses.delayed_tools import (
        _execution_outcome,
    )
    from custom_components.extended_openai_conversation_responses.execution_outcomes import (
        execute_backend,
        execution_attempt,
    )
    from homeassistant.helpers import llm

    marker = tmp_path / "effect.txt"
    code = "from pathlib import Path; Path('effect.txt').write_text('applied'); "
    code += (
        "import time; time.sleep(10)" if exit_code is None else "raise SystemExit(7)"
    )
    argv = [sys.executable, "-c", code]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    function = BashFunction()
    config = function.validate_schema(
        {
            "type": "bash",
            "command": command,
            "allow_unsafe_shell": True,
            "restrict_to_workspace": False,
            "cwd": str(tmp_path),
        }
    )
    call = llm.ToolInput(
        id="shell-effect", tool_name="command", tool_args={"timeout": 1}
    )
    with execution_attempt(
        SimpleNamespace(), call, {"function": config}, observe_producer_failures=True
    ) as attempt:
        if exit_code is None:
            with pytest.raises(
                HomeAssistantError, match="may have taken effect"
            ) as failure:
                await execute_backend(function, hass, config, call.tool_args, None, [])
            assert _execution_outcome(attempt, None, failure.value) == "indeterminate"
        else:
            result = await execute_backend(
                function, hass, config, call.tool_args, None, []
            )
            assert not isinstance(result, BackendExecutionFailure)
            assert result == {"exit_code": 7, "stdout": ""}
            assert attempt.receipts[0].outcome == "completed"
            assert _execution_outcome(attempt, result, None) == "partial"
    assert marker.read_text() == "applied"


@pytest.mark.parametrize(
    ("stage", "receipt_outcome", "delayed_outcome"),
    [
        ("launch", "uncertain", "indeterminate"),
        ("collect", "completed", "partial"),
        ("decode", "completed", "partial"),
    ],
)
async def test_bash_real_effect_survives_lost_launch_or_output(
    hass, tmp_path, monkeypatch, stage, receipt_outcome, delayed_outcome
):
    from types import SimpleNamespace

    from custom_components.extended_openai_conversation_responses.delayed_tools import (
        _execution_outcome,
    )
    from custom_components.extended_openai_conversation_responses.exceptions import (
        EffectOutcomeUnknown,
        EffectResultUnavailable,
    )
    from custom_components.extended_openai_conversation_responses.execution_outcomes import (
        execute_backend,
        execution_attempt,
    )
    from custom_components.extended_openai_conversation_responses.functions import bash
    from homeassistant.helpers import llm

    create_shell = bash.asyncio.create_subprocess_shell
    read_output = bash._read_bounded_stream

    async def lose_launch_acknowledgement(*args, **kwargs):
        process = await create_shell(*args, **kwargs)
        await process.communicate()
        raise RuntimeError("launch acknowledgement lost")

    async def lose_output(stream):
        await read_output(stream)
        raise RuntimeError("output collection lost")

    def fail_decode(*args):
        raise UnicodeError("output decode failed")

    if stage == "launch":
        monkeypatch.setattr(
            bash.asyncio, "create_subprocess_shell", lose_launch_acknowledgement
        )
        error_type = EffectOutcomeUnknown
    else:
        error_type = EffectResultUnavailable
        if stage == "collect":
            monkeypatch.setattr(bash, "_read_bounded_stream", lose_output)
        else:
            monkeypatch.setattr(bash, "_decode_bounded_output", fail_decode)

    marker = tmp_path / "effect.txt"
    argv = [
        sys.executable,
        "-c",
        "from pathlib import Path; Path('effect.txt').write_text('applied'); print('done')",
    ]
    command = subprocess.list2cmdline(argv) if os.name == "nt" else shlex.join(argv)
    function = BashFunction()
    config = function.validate_schema(
        {
            "type": "bash",
            "command": command,
            "allow_unsafe_shell": True,
            "restrict_to_workspace": False,
            "cwd": str(tmp_path),
        }
    )
    call = llm.ToolInput(id="command", tool_name="command", tool_args={})

    with execution_attempt(SimpleNamespace(), call, {"function": config}) as attempt:
        with pytest.raises(error_type) as failure:
            await execute_backend(function, hass, config, call.tool_args, None, [])
        assert [
            receipt.outcome for receipt in attempt.receipts if receipt.kind == "bash"
        ] == [receipt_outcome]
        assert _execution_outcome(attempt, None, failure.value) == delayed_outcome
    assert marker.read_text() == "applied"
