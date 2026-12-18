"""Test publication against real predecessor documents and generated metadata."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys

from hypothesis import given, settings, strategies as st
from packaging.version import Version
import pytest

from ci.catalog_contract_guard import (
    guard_fresh_default,
    guard_publication,
    model_digest,
)
from custom_components.extended_openai_conversation_responses import (
    model_catalog as catalog,
)
from custom_components.extended_openai_conversation_responses.agent_config import (
    agent_config_defaults,
)
from custom_components.extended_openai_conversation_responses.const import (
    DEFAULT_AI_TASK_OPTIONS,
)
from custom_components.extended_openai_conversation_responses.helpers import (
    DEFAULT_OPENAI_SETUP_MODEL,
    new_agent_options,
)
from custom_components.extended_openai_conversation_responses.model_capabilities import (
    frontend_capabilities,
)
from custom_components.extended_openai_conversation_responses.request import (
    build_provider_request_snapshot,
)


def _record(document, model_id="gpt-6-astra"):
    return next(record for record in document["models"] if record["id"] == model_id)


@settings(max_examples=18)
@given(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(),
        st.lists(st.integers()),
        st.dictionaries(st.text(), st.integers()),
    )
)
def test_wrong_metadata_type_is_rejected_from_wire_and_cache(value):
    document = deepcopy(catalog.BUNDLED_CATALOG)
    _record(document)["tools"]["function"]["responses"]["support"] = value
    with pytest.raises(ValueError, match="Invalid tool support"):
        catalog.validate_or_migrate_catalog(document)
    with pytest.raises(ValueError, match="Invalid tool support"):
        catalog.parse_catalog(json.dumps(document).encode())


def _tool_rule(allowed, efforts):
    if not allowed:
        return {"support": "never"}
    if allowed == set(efforts):
        return {"support": "always"}
    if None in allowed:
        return {
            "support": "conditional",
            "excludes": {"reasoning_effort": sorted(set(efforts) - allowed)},
        }
    return {"support": "conditional", "requires": {"reasoning_effort": sorted(allowed)}}


@settings(max_examples=30)
@given(st.sampled_from(["function", "web_search"]), st.data())
def test_tool_transition_is_compatible_exactly_when_old_combinations_are_preserved(
    tool, choices
):
    before = deepcopy(catalog.BUNDLED_CATALOG)
    api = "chat_completions" if tool == "function" else "responses"
    efforts = (None, *_record(before)["reasoning"]["by_api"][api]["efforts"])
    effort_sets = st.sets(st.sampled_from(efforts))
    allowed = choices.draw(effort_sets, label="previous")
    updated = choices.draw(effort_sets, label="updated")
    _record(before)["tools"][tool][api] = _tool_rule(allowed, efforts)
    after = deepcopy(before)
    _record(after)["tools"][tool][api] = _tool_rule(updated, efforts)
    if allowed <= updated:
        catalog.validate_catalog_transition(before, after)
    else:
        with pytest.raises(ValueError, match="cannot remove"):
            catalog.validate_catalog_transition(before, after)


@settings(max_examples=12)
@given(
    st.lists(st.integers(min_value=128000, max_value=256000), min_size=1, max_size=5)
)
def test_sparse_snapshot_chain_is_restart_equivalent_and_publication_isolated(ceilings):
    value = deepcopy(catalog.BUNDLED_CATALOG)
    value["catalog_version"] += 1
    parent = "gpt-6-astra"
    value["models"] = []
    for index, ceiling in enumerate(ceilings):
        model = f"snapshot-{index}"
        value["models"].append(
            {
                "id": model,
                "display_name": model,
                "kind": "snapshot",
                "alias_of": parent,
                "limits": {"max_output_tokens": ceiling},
            }
        )
        parent = model
    prepared = catalog.validate_catalog(value)
    catalog.validate_catalog_transition(None, prepared)
    original = json.dumps(prepared).encode()
    try:
        catalog.activate_catalog(prepared)
        expected = catalog.model_metadata(parent)
        assert expected["limits"]["max_output_tokens"] == ceilings[-1]
        assert (
            expected["limits"]["context_tokens"]
            == catalog.catalog_model_metadata(None, "gpt-6-astra")["limits"][
                "context_tokens"
            ]
        )
        _record(prepared.merged, parent)["limits"]["max_output_tokens"] = 1
        assert catalog.model_metadata(parent) == expected
        returned = catalog.model_metadata(parent)
        returned["api"]["responses"] = False
        value["models"][-1]["limits"]["max_output_tokens"] = 1
        catalog.activate_catalog(catalog.parse_catalog(original))
        assert catalog.model_metadata(parent) == expected
        assert catalog.model_metadata(f"unlisted-{parent}")["status"] == "unknown"
    finally:
        catalog.activate_catalog(None)


@pytest.mark.parametrize("provider", ["openai", "azure"])
@pytest.mark.parametrize("model", ["o3-pro", "o3-pro-2025-06-10"])
def test_exact_provider_projection_agrees_with_request_construction_and_frontend(
    provider, model
):
    metadata = catalog.catalog_model_metadata(None, model, provider=provider)
    frontend = frontend_capabilities(model, metadata)
    entry = {"api_provider": provider}
    request = build_provider_request_snapshot(
        {"chat_model": model, "api_mode": "responses"}, entry
    )
    recommended = metadata["recommended_profile"]["reasoning_effort"]
    assert request.api_kwargs.get("reasoning", {}).get("effort") == recommended
    assert frontend["evaluations"]["responses"][recommended or "null"]["reasoning"]
    assert not frontend["evaluations"]["chat_completions"][recommended or "null"][
        "reasoning"
    ]


@pytest.mark.parametrize("options", [agent_config_defaults(), DEFAULT_AI_TASK_OPTIONS])
def test_actual_new_assistant_options_keep_a_current_default_with_working_tools(
    options,
):
    entry = {"base_url": "https://api.openai.com/v1"}
    new_options = new_agent_options(options, entry)
    assert catalog.model_metadata(new_options["chat_model"])["status"] == "current"
    request = build_provider_request_snapshot(new_options, entry, tools_required=True)
    assert request.structured_outputs
    assert request.api_kwargs["model"] == DEFAULT_OPENAI_SETUP_MODEL


@pytest.mark.parametrize(
    "change", ["no-bump", "removed", "narrowed", "minimum", "additive"]
)
def test_publication_guard_uses_the_predecessor_without_current_overlay(
    monkeypatch, change
):
    base = deepcopy(catalog.BUNDLED_CATALOG)
    candidate = deepcopy(base)
    candidate["catalog_version"] += 1
    if change == "no-bump":
        candidate["catalog_version"] -= 1
        _record(candidate)["display_name"] = "Republished at the same version"
    elif change == "removed":
        candidate["models"].remove(_record(candidate))
    elif change == "narrowed":
        _record(candidate)["reasoning"]["by_api"]["chat_completions"]["efforts"].remove(
            "xhigh"
        )
    elif change == "minimum":
        candidate["compatibility"]["minimum_eoai_version"] = "6.8.2"
    else:
        _record(candidate)["limits"]["max_output_tokens"] += 1
    monkeypatch.setattr(catalog, "BUNDLED_CATALOG", catalog.validate_catalog(candidate))
    old_bytes = json.dumps(base).encode()
    if change == "additive":
        guard_publication(catalog, old_bytes)
    else:
        expected = {
            "no-bump": "catalog_version",
            "removed": "distributed model IDs",
            "narrowed": "reasoning effort choices",
            "minimum": "older minimum",
        }
        with pytest.raises(ValueError, match=expected[change]):
            guard_publication(catalog, old_bytes)


@pytest.mark.parametrize(
    ("model", "budget"),
    [("gpt-5-mini", 500), ("absent-model", 500), ("gpt-6-astra", 200_000)],
)
def test_guard_rejects_deprecated_unknown_or_inadequate_fresh_defaults(model, budget):
    with pytest.raises(ValueError, match="Unsuitable fresh-assistant default"):
        guard_fresh_default(catalog, model, budget)


def test_sparse_updates_cannot_implicitly_reinstate_a_deprecated_model():
    before = deepcopy(catalog.BUNDLED_CATALOG)
    retired = _record(before)
    retired.update(status="deprecated", shutdown_at="2027-04-01")
    after = deepcopy(catalog.BUNDLED_CATALOG)
    after["models"].remove(_record(after))
    with pytest.raises(ValueError, match="implicitly change retirement metadata"):
        catalog.validate_catalog_transition(before, after)
    after["models"].append(deepcopy(_record(catalog.BUNDLED_CATALOG)))
    catalog.validate_catalog_transition(
        before, after
    )  # An explicit correction is valid.


def test_lightweight_guard_does_not_import_home_assistant():
    command = """
import sys
sys.modules["homeassistant"] = None
from ci.catalog_contract_guard import CATALOG, COMPONENT, catalog_consumer, declared_default, guard_fresh_default, guard_publication
with catalog_consumer(COMPONENT) as consumer:
    guard_fresh_default(consumer, declared_default("helpers.py", "DEFAULT_OPENAI_SETUP_MODEL"), declared_default("const.py", "DEFAULT_MAX_TOKENS"))
    guard_publication(consumer, CATALOG.read_bytes())
"""
    subprocess.run(
        [sys.executable, "-c", command],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "reviewed",
        "wrong-digest",
        "same-release",
        "dependent-snapshot",
        "derived-exact-id",
        "absent",
    ],
)
def test_publication_migration_only_allows_the_reviewed_effective_model(
    monkeypatch, scenario
):
    old = deepcopy(catalog.BUNDLED_CATALOG)
    old["compatibility"]["minimum_eoai_version"] = "6.8.3"
    model_id = "o3-pro" if scenario == "derived-exact-id" else "gpt-6-astra"
    if scenario == "dependent-snapshot":
        old["models"].append(
            {
                "id": "dependent",
                "display_name": "Dependent snapshot",
                "kind": "snapshot",
                "alias_of": model_id,
            }
        )
    new = deepcopy(old)
    new["catalog_version"] += 1
    current_release = Version("6.8.4")
    monkeypatch.setattr(catalog, "EOAI_VERSION", current_release)
    new["compatibility"]["minimum_eoai_version"] = (
        "6.8.3" if scenario == "same-release" else str(current_release)
    )
    metadata = _record(new, model_id)
    if scenario == "derived-exact-id":
        metadata["limits"]["max_output_tokens"] -= 1
    else:
        metadata["reasoning"]["by_api"]["chat_completions"]["efforts"].remove("xhigh")
    prepared = catalog.validate_catalog(new)
    approval = {
        "model": model_id,
        "from_catalog_version": old["catalog_version"],
        "to_catalog_version": new["catalog_version"],
        "before": model_digest(catalog.validate_catalog(old).resolved[model_id]),
        "after": "0" * 64
        if scenario == "wrong-digest"
        else model_digest(prepared.resolved[model_id]),
        "reason": "Validated integration migration for the previously advertised choice",
    }
    monkeypatch.setattr(catalog, "BUNDLED_CATALOG", prepared)
    args = (catalog, json.dumps(old).encode())
    kwargs = {
        "previous_integration": Version("6.8.3"),
        "migrations": () if scenario == "absent" else (approval,),
    }
    if scenario == "reviewed":
        guard_publication(*args, **kwargs)
        with pytest.raises(ValueError, match="reasoning effort choices"):
            catalog.validate_catalog_transition(old, prepared)
    else:
        message = {
            "wrong-digest": "exact effective records",
            "same-release": "new integration release",
            "dependent-snapshot": "reasoning effort choices for dependent",
            "derived-exact-id": "cannot lower max output.*o3-pro-2025-06-10",
            "absent": "reasoning effort choices",
        }
        with pytest.raises(ValueError, match=message[scenario]):
            guard_publication(*args, **kwargs)


def test_publication_preserves_recognition_of_implicit_o3_pro_snapshot(monkeypatch):
    """The historical alias recognized an exact ID even without a distributed row."""
    snapshot = "o3-pro-2025-06-10"
    alias_only = deepcopy(catalog.BUNDLED_CATALOG)
    alias_only["models"].remove(_record(alias_only, snapshot))
    before_alias = deepcopy(alias_only)
    before_alias["models"].remove(_record(before_alias, "o3-pro"))
    before_alias["catalog_version"] -= 1
    monkeypatch.setattr(
        catalog, "BUNDLED_CATALOG", catalog.validate_catalog(alias_only)
    )
    guard_publication(catalog, json.dumps(before_alias).encode())

    updated = deepcopy(alias_only)
    updated["catalog_version"] += 1
    explicit = {
        **_record(updated, "o3-pro"),
        "id": snapshot,
        "kind": "snapshot",
        "display_name": "Exact",
    }
    updated["models"].append(explicit)
    previous = json.dumps(alias_only).encode()
    monkeypatch.setattr(catalog, "BUNDLED_CATALOG", catalog.validate_catalog(updated))
    guard_publication(catalog, previous)

    explicit["status"] = "unknown"
    explicit.pop("shutdown_at", None)
    explicit.pop("deprecated_at", None)
    monkeypatch.setattr(catalog, "BUNDLED_CATALOG", catalog.validate_catalog(updated))
    with pytest.raises(
        ValueError, match=f"cannot remove model recognition for {snapshot}"
    ):
        guard_publication(catalog, previous)
