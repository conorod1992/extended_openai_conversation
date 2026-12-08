"""Contracts for the independently dispatched live OpenAI release lanes."""

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from ci.live_openai_evidence import (
    CACHE_JOURNEY,
    LIVE_OPENAI_JOURNEYS,
    LIVE_OPENAI_MODELS,
    live_openai_journeys,
)
from tests_real_ha import test_live_openai_full_e2e as live

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def _workflow(name):
    return yaml.load(
        (WORKFLOWS / name).read_text(encoding="utf-8"), Loader=yaml.BaseLoader
    )


def test_release_models_reuse_the_exact_candidate_journey():
    release = _workflow("live-openai-release-models.yml")
    reusable = _workflow("live-openai-full-e2e.yml")
    assert set(release["on"]) == {"workflow_dispatch"}
    assert set(reusable["on"]) == {"workflow_dispatch", "workflow_call"}
    caller = release["jobs"]["live"]
    assert caller["strategy"]["matrix"]["model"] == list(LIVE_OPENAI_MODELS)
    assert caller["strategy"]["fail-fast"] == "false"
    assert caller["uses"] == "./.github/workflows/live-openai-full-e2e.yml"
    assert caller["with"]["release_models"] == "true"
    assert (
        reusable["on"]["workflow_dispatch"]["inputs"]["prompt_cache_only"]["default"]
        == "false"
    )

    job = reusable["jobs"]["live-e2e"]
    for condition in (caller["if"], job["if"]):
        assert (
            "github.repository == 'conorod1992/extended_openai_conversation'"
            in condition
        )
        assert "github.actor == 'conorod1992'" in condition
        assert "github.ref == 'refs/heads/develop'" in condition
        assert "github.ref_protected" in condition
    assert "OPENAI_API_KEY" not in job["env"]
    checkout, verification = job["steps"][:2]
    assert checkout["with"]["ref"] == "${{ github.sha }}"
    assert checkout["with"]["persist-credentials"] == "false"
    commands = verification["run"].splitlines()
    trust_checkout = 'git config --global --add safe.directory "$GITHUB_WORKSPACE"'
    read_head = 'checkout_sha="$(git rev-parse HEAD)"'
    require_exact_sha = 'test "$checkout_sha" = "$GITHUB_SHA"'
    assert commands.index(trust_checkout) < commands.index(read_head)
    assert commands.index(read_head) < commands.index(require_exact_sha)
    assert not any("release.yml" in step.get("uses", "") for step in job["steps"])
    artifact = job["steps"][-1]
    assert artifact["with"]["path"] == "live-openai-full-e2e-report.json"
    assert "attempt-${{ github.run_attempt }}-" in artifact["with"]["name"]


def test_live_journeys_have_stable_evidence_keys_and_bounded_requests():
    assert set(LIVE_OPENAI_JOURNEYS) == {
        "device_state",
        "function_tool",
        "persistent_memory",
        "knowledge_library",
        "hosted_web_search",
    }
    assert live._MAX_REQUESTS <= 3
    assert live_openai_journeys("release") == (*LIVE_OPENAI_JOURNEYS, CACHE_JOURNEY)
    assert live_openai_journeys("cache") == (CACHE_JOURNEY,)
    assert live_openai_journeys("standard") == LIVE_OPENAI_JOURNEYS
    assert (
        live._JOURNEY_TIMEOUT * 2 * len(live_openai_journeys("release"))
        < live._CHILD_TIMEOUT
    )


@pytest.mark.parametrize(
    ("issue", "dispatch", "tool_failed", "recovers", "expected_status", "attempts"),
    [
        ("provider_rate_limited", False, False, True, "success", 2),
        ("provider_unavailable", False, False, False, "inconclusive", 2),
        ("provider_rate_limited", True, False, False, "inconclusive", 1),
        ("insufficient_quota", False, False, False, "inconclusive", 1),
        (None, False, False, False, "failed", 1),
        ("provider_unavailable", True, True, False, "failed", 1),
    ],
)
async def test_live_retry_is_only_for_an_isolated_transient_provider_failure(
    monkeypatch, issue, dispatch, tool_failed, recovers, expected_status, attempts
):
    monkeypatch.setattr(
        live,
        "ProviderTrace",
        lambda _agent: SimpleNamespace(
            installed=nullcontext,
            requests=[],
            dispatches=[dispatch] if dispatch else [],
            failure_type=None,
            provider_issue=None,
            tool_failed=tool_failed,
        ),
    )
    pause = AsyncMock()
    monkeypatch.setattr(live.asyncio, "sleep", pause)
    calls = 0

    async def journey(_hass, trace):
        nonlocal calls
        calls += 1
        trace.requests.append({})
        if calls == 1 or not recovers:
            trace.provider_issue = issue
            raise live.JourneyFailure("Synthetic journey failure")

    result = await live._run_journey(None, None, journey)
    assert result["status"] == expected_status
    assert calls == result["attempts"] == result["provider_calls"] == attempts
    assert pause.await_count == attempts - 1
