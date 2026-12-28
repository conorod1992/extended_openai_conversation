"""Deterministic covering states, checked against EOAI's actual validators.

The dimensions are intentionally semantic choices.  Scalar payload boundaries and
large collections have their own tests and are classified in the field contract.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from itertools import combinations, product
import json
import os
from pathlib import Path
import random
from time import perf_counter
from types import MappingProxyType
from typing import Any

from custom_components.extended_openai_conversation_responses import agent_config, const
from custom_components.extended_openai_conversation_responses.model_capabilities import (
    ModelCapabilityError,
    get_model_capabilities,
    model_capability_snapshot,
    select_api_path,
)
from custom_components.extended_openai_conversation_responses.model_catalog import (
    BUNDLED_CATALOG,
    all_reasoning_efforts,
)
from custom_components.extended_openai_conversation_responses.request import (
    build_provider_request_snapshot,
)
from homeassistant.exceptions import HomeAssistantError

TOOL = {
    "spec": {
        "name": "coverage_marker",
        "description": "Record a harmless marker",
        "parameters": {"type": "object", "properties": {}},
    },
    "function": {
        "type": "script",
        "sequence": [
            {"action": "coverage_probe.record", "data": {"marker": "generated-action"}}
        ],
    },
    "enabled": True,
}
DISABLED_TOOL = {**TOOL, "enabled": False}
GROUP = {
    "id": "coverage-group",
    "name": "Coverage group",
    "description": "Coverage marker",
    "loading_mode": "always",
    "functions": ["coverage_marker"],
    "enabled": True,
}

# The full resolved bundle is the model dimension. The field contract snapshots
# these IDs so adding or removing a model requires an explicit matrix review.
MODEL_IDS = tuple(sorted(BUNDLED_CATALOG.resolved))

DIMENSIONS: dict[str, tuple[Any, ...]] = {
    "chat_model": MODEL_IDS,
    "api_mode": tuple(item["key"] for item in const.API_MODE_OPTIONS),
    "reasoning_profile": ("recommended", *all_reasoning_efforts()),
    "sampling": ("default", "temperature", "top_p"),
    "service_tier": tuple(const.SERVICE_TIER_OPTIONS),
    "web_search": (False, True),
    "web_search_context": tuple(const.WEB_SEARCH_CONTEXT_OPTIONS),
    "function_tools": ("none", "direct", "disabled"),
    "function_groups": ("none", "always", "on_demand"),
    "function_tool_error_recovery": (False, True),
    "shorten_tool_call_id": (False, True),
    "memory_mode": ("off", "manual", "automatic"),
    "memory_retrieval_mode": ("lexical", "hybrid"),
    "memory_auto_retrieve_limit": (0, 3),
    "knowledge_enabled": (False, True),
    "archive": ("off", "private", "shared"),
    "temporary_memory": ("off", "balanced", "eager"),
    "guest_mode_enabled": (False, True),
    "guest_function_policy": ("off", "custom"),
    "guest_knowledge_policy": ("off", "custom"),
    "guest_shared_memory_policy": tuple(const.GUEST_SHARED_MEMORY_POLICIES),
    "guest_web_search": (False, True),
    "shared_memory_mode": ("disabled", "explicit"),
    "local_intents_enabled": (False, True),
    "local_intent_exclusions": ("none", "turn_on"),
    "local_intent_delayed_commands_to_ai": (False, True),
    "conversation_continuity": ("ha_default", "user", "device"),
    "voice_scope_policy": ("unretained", "shared", "default_user", "device_mapping"),
    # Generated states are newly authored. Legacy unmapped device mapping is
    # covered separately as saved configuration, where it stays unretained.
    "voice_unmapped_policy": tuple(const.VOICE_UNMAPPED_POLICIES),
    "voice_device_mappings": ("none", "mapped"),
    "exposed_entities_enabled": (False, True),
    "speech_processing_enabled": (False, True),
    "speech_behavior": ("plain", "strip", "regex"),
    "retention": ("default", "short"),
    "template_context": ("default", "off", "custom"),
    "advanced_options": (False, True),
}

TRIPLE_GROUPS = (
    ("chat_model", "api_mode", "reasoning_profile"),
    ("chat_model", "api_mode", "web_search"),
    ("api_mode", "reasoning_profile", "function_tools"),
    ("memory_mode", "knowledge_enabled", "guest_mode_enabled"),
    ("function_tools", "function_groups", "guest_mode_enabled"),
    ("conversation_continuity", "voice_scope_policy", "voice_device_mappings"),
)
CAPABILITY_KEYS = (
    "chat_model",
    "api_mode",
    "reasoning_profile",
    "web_search",
    "function_tools",
    "function_groups",
    "service_tier",
)


def _config(state: dict[str, Any]) -> dict[str, Any]:
    derived = {
        "function_groups",
        "service_tier",
        "local_intent_exclusions",
        "voice_device_mappings",
    }
    config = {
        k: v
        for k, v in state.items()
        if k in agent_config.AGENT_CONFIG_FIELDS and k not in derived
    }
    model = state["chat_model"]
    recommended = BUNDLED_CATALOG.resolved[model]["recommended_profile"][
        "reasoning_effort"
    ]
    profile = state["reasoning_profile"]
    if profile == "recommended":
        if recommended is not None:
            config["reasoning_effort"] = recommended
    elif profile == "none":
        config["reasoning_effort"] = "none"
    else:
        config["reasoning_effort"] = profile
    sampling = state["sampling"]
    if sampling == "temperature":
        config["temperature"] = 0.3
    elif sampling == "top_p":
        config["top_p"] = 0.8
    if state["service_tier"] != "default":
        config["service_tier"] = state["service_tier"]
    tools = state["function_tools"]
    config["functions"] = []
    if tools != "none":
        config["functions"] = [TOOL if tools == "direct" else DISABLED_TOOL]
    group = state["function_groups"]
    config["function_groups"] = []
    if group != "none":
        config["function_groups"] = [{**GROUP, "loading_mode": group}]
    archive = state["archive"]
    config["archive_enabled"] = archive != "off"
    config["shared_archive_enabled"] = archive == "shared"
    config["local_intent_exclusions"] = (
        ["HassTurnOn"] if state["local_intent_exclusions"] == "turn_on" else []
    )
    config["voice_device_mappings"] = (
        {"coverage-device": "user:coverage-owner"}
        if state["voice_device_mappings"] == "mapped"
        else {}
    )
    if state["voice_scope_policy"] == "default_user":
        config["voice_default_user_id"] = "coverage-owner"
    if state["speech_behavior"] == "plain":
        config.update(speech_strip_markdown=False, speech_strip_urls=False, speech_skip_struck=False)
    elif state["speech_behavior"] == "strip":
        config.update(speech_strip_markdown=True, speech_strip_urls=True, speech_skip_struck=True)
    elif state["speech_behavior"] == "regex":
        config["speech_regex_replacements"] = [
            {"pattern": "alpha", "replacement": "beta"}
        ]
    if state["retention"] == "short":
        config.update(
            archive_retention_days=7,
            usage_request_retention_days=7,
            usage_run_retention_days=7,
        )
    if state["template_context"] == "off":
        config["current_datetime_enabled"] = False
    elif state["template_context"] == "custom":
        config.update(
            current_datetime_enabled=True,
            current_datetime_template="Coverage date: {{ now().year }}",
            exposed_entities_template="Coverage entities: {{ exposed_entities | length }}",
        )
    return config


def normalized_state(state: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Use production normalization and request-path selection as the oracle."""
    normalized = agent_config.normalize_agent_config(_config(state))
    from custom_components.extended_openai_conversation_responses.request import (
        conversation_tools_required,
    )

    request = build_provider_request_snapshot(
        normalized, {}, tools_required=conversation_tools_required(normalized)
    )
    return normalized, request.api_mode


def _valid(state: dict[str, Any]) -> tuple[bool, str]:
    try:
        # Most exclusions are capability constraints.  Resolve these through the
        # catalogue consumer before paying for YAML/template normalization.
        model = state["chat_model"]
        profile = state["reasoning_profile"]
        effort = (
            BUNDLED_CATALOG.resolved[model]["recommended_profile"]["reasoning_effort"]
            if profile == "recommended"
            else profile
        )
        # Keep authoritative metadata isolated while avoiding repeated deep copies
        # inside this one capability decision. Never cache across generations.
        with model_capability_snapshot(model, get_model_capabilities(model)):
            select_api_path(
                model,
                state["api_mode"],
                True,  # Every generated fresh conversation exposes its lifecycle tool.
                effort,
                state["web_search"],
            )
        normalized_state(state)
    except (
        agent_config.AgentConfigError,
        ModelCapabilityError,
        HomeAssistantError,
    ) as error:
        return False, f"{type(error).__name__}:{str(error).split(':', 1)[0][:80]}"
    return True, ""


def obligations(state: dict[str, Any]) -> frozenset[tuple[tuple[str, Any], ...]]:
    pairs = [tuple((k, state[k]) for k in keys) for keys in combinations(DIMENSIONS, 2)]
    triples = [tuple((k, state[k]) for k in keys) for keys in TRIPLE_GROUPS]
    return frozenset((*pairs, *triples))


@dataclass(frozen=True)
class CoveringSuite:
    cases: tuple[dict[str, Any], ...]
    obligations: frozenset[tuple[tuple[str, Any], ...]]
    excluded: dict[str, int]
    exploratory_count: int

    def reviewed_inventory(self) -> dict[str, Any]:
        """Canonical admissibility boundary, independent of covering-set choices."""
        serialized = sorted(json.dumps(item) for item in self.obligations)
        return {
            "obligation_count": len(serialized),
            "obligation_digest": sha256(json.dumps(serialized).encode()).hexdigest(),
            "excluded": self.excluded,
        }

    def assert_reviewed_inventory(self, reviewed: dict[str, Any]) -> None:
        assert self.reviewed_inventory() == reviewed, (
            "Reviewed valid configuration coverage or exclusion reasons changed; "
            "inspect lost/added obligations and review the admissibility boundary"
        )

    def evidence(self, seed: int) -> dict[str, Any]:
        pair_count = sum(len(item) == 2 for item in self.obligations)
        triple_count = len(self.obligations) - pair_count
        return {
            "seed": seed,
            "dimensions": len(DIMENSIONS),
            "cases": len(self.cases),
            "pair_obligations_total": pair_count,
            "pair_obligations_covered": pair_count,
            "triple_obligations_total": triple_count,
            "triple_obligations_covered": triple_count,
            "excluded": self.excluded,
            "exploratory_count": self.exploratory_count,
            "models": sorted({case["chat_model"] for case in self.cases}),
            "apis": sorted({case["api_mode"] for case in self.cases}),
            "case_ids": [
                sha256(json.dumps(case, sort_keys=True).encode()).hexdigest()[:12]
                for case in self.cases
            ],
        }


@dataclass(frozen=True)
class CoveringInputs:
    """Seed-independent witnesses validated through the production request path."""

    witnesses: Mapping[str, Mapping[str, Any]]
    required: frozenset[tuple[tuple[str, Any], ...]]
    excluded: Mapping[str, int]
    capability_by_model: tuple[tuple[Mapping[str, Any], ...], ...]


def prepare_covering_inputs(
    timings: dict[str, float] | None = None,
) -> CoveringInputs:
    """Enumerate feasible obligations and production exclusions once."""
    if timings is None:
        timings = {}
    phase_started = perf_counter()
    default = {key: values[0] for key, values in DIMENSIONS.items()}
    # 'auto' is not supported by every model. Use the universally valid omitted
    # tier when searching unrelated obligations; explicit tiers are still covered.
    default["service_tier"] = "default"
    candidates: dict[str, dict[str, Any]] = {}
    required: set[tuple[tuple[str, Any], ...]] = set()
    excluded: dict[str, int] = {}
    keys_to_cover = (*combinations(DIMENSIONS, 2), *TRIPLE_GROUPS)
    # Exhaust the small capability-interaction core through production validation.
    # Every remaining field has an independent normalized representation, so this
    # supplies a witness for each feasible pair/triple without heuristic retries.
    capability_states = []
    capability_rejected = []
    for values in product(*(DIMENSIONS[key] for key in CAPABILITY_KEYS)):
        cap = dict(zip(CAPABILITY_KEYS, values, strict=True))
        state = default | cap
        valid, reason = _valid(state)
        if valid:
            capability_states.append(cap)
        else:
            capability_rejected.append((cap, reason))
    # Witness feasibility and exclusion reasons must not depend on the seed.
    # Randomize the final cover below, after establishing this fixed boundary.
    timings["capability_enumeration_and_validation_seconds"] = (
        perf_counter() - phase_started
    )
    phase_started = perf_counter()
    capability_index: dict[
        tuple[str, ...], dict[tuple[Any, ...], list[dict[str, Any]]]
    ] = {}
    capability_key_sets = {
        tuple(key for key in CAPABILITY_KEYS if key in keys) for keys in keys_to_cover
    }
    for key_set in capability_key_sets:
        capability_index[key_set] = {}
    for cap in capability_states:
        for key_set, index in capability_index.items():
            index.setdefault(tuple(cap[key] for key in key_set), []).append(cap)
    timings["capability_index_seconds"] = perf_counter() - phase_started
    phase_started = perf_counter()
    # Preserve the first production rejection for each projection, exactly as
    # the previous linear search did, without rescanning all rejected states.
    rejection_index = {key_set: {} for key_set in capability_key_sets}
    for cap, reason in capability_rejected:
        for key_set, index in rejection_index.items():
            index.setdefault(tuple(cap[key] for key in key_set), reason)
    for keys in keys_to_cover:
        for values in product(*(DIMENSIONS[key] for key in keys)):
            obligation = tuple(zip(keys, values, strict=True))
            if obligation in required:
                continue
            fixed = dict(obligation)
            witness = None
            rejected_reason = None
            compatible_keys = tuple(key for key in CAPABILITY_KEYS if key in fixed)
            compatible_values = tuple(fixed[key] for key in compatible_keys)
            for cap in capability_index[compatible_keys].get(compatible_values, ()):
                if any(fixed[key] != cap[key] for key in keys if key in cap):
                    continue
                state = default | cap | fixed
                valid, reason = _valid(state)
                if valid:
                    witness = state
                    break
                rejected_reason = reason
            if witness is not None:
                required.add(obligation)
                candidates[json.dumps(witness, sort_keys=True)] = witness
            else:
                if rejected_reason is None:
                    rejected_reason = rejection_index[compatible_keys].get(
                        compatible_values, "no production-valid capability completion"
                    )
                reason = rejected_reason
                excluded[reason] = excluded.get(reason, 0) + 1
            # An obligation with no capability witness is genuinely excluded by
            # production config/request validation (within these dimensions).
    timings["obligation_witness_search_seconds"] = perf_counter() - phase_started
    return CoveringInputs(
        witnesses=MappingProxyType({
            name: MappingProxyType(state) for name, state in candidates.items()
        }),
        required=frozenset(required),
        excluded=MappingProxyType(excluded),
        capability_by_model=tuple(
            tuple(MappingProxyType(cap) for cap in capabilities)
            for capabilities in capability_index[("chat_model",)].values()
        ),
    )


def _compact_model_cases(cases: list[dict[str, Any]]) -> None:
    """Keep the catalog matrix bounded without dropping any required combination."""
    coverage = [obligations(case) for case in cases]
    counts = Counter(item for covered in coverage for item in covered)
    for index in reversed(range(len(cases))):
        counts.subtract(coverage[index])
        # A later greedy choice may already cover this entire case. Otherwise
        # try moving its remaining requirements into another case for this model.
        needed = {item for item in coverage[index] if not counts[item]}
        if needed:
            fixed = dict(pair for item in needed for pair in item)
            for other, case in enumerate(cases):
                if other == index or case["chat_model"] != cases[index]["chat_model"]:
                    continue
                candidate = case | fixed
                covered = obligations(candidate)
                if any(counts[item] == 1 for item in coverage[other] - covered):
                    continue
                if not _valid(candidate)[0]:
                    continue
                counts.subtract(coverage[other])
                counts.update(covered)
                cases[other] = candidate
                coverage[other] = covered
                break
            else:
                counts.update(coverage[index])
                continue
        cases.pop(index)
        coverage.pop(index)


def generate(
    seed: int,
    *,
    heavy: bool,
    budget: int | None = None,
    inputs: CoveringInputs | None = None,
) -> CoveringSuite:
    """Generate a seeded cover of all production-feasible obligations."""
    profile = os.environ.get("EOAI_GENERATOR_PROFILE") == "1"
    timings: dict[str, float] = {}
    generation_started = perf_counter()
    if inputs is None:
        inputs = prepare_covering_inputs(timings)
    rng = random.Random(seed)
    candidates = {name: dict(state) for name, state in inputs.witnesses.items()}
    required = inputs.required
    phase_started = perf_counter()
    # Diverse valid candidates make the cover small without removing a single
    # obligation. Give each model a share of the pool, including models whose
    # valid API or reasoning combinations are rare under uniform sampling.
    capability_by_model = inputs.capability_by_model
    diverse = 0
    for attempt in range(6000):
        # Give the expanded catalogue enough cross-feature candidates to keep
        # the final covering suite within its existing case budget.
        if diverse >= 3600:
            break
        capability = rng.choice(capability_by_model[attempt % len(capability_by_model)])
        state = {
            key: capability[key] if key in capability else rng.choice(values)
            for key, values in DIMENSIONS.items()
        }
        if not _valid(state)[0]:
            continue
        fingerprint = json.dumps(state, sort_keys=True)
        if fingerprint not in candidates:
            candidates[fingerprint] = state
            diverse += 1
    timings["diverse_candidate_validation_seconds"] = perf_counter() - phase_started
    phase_started = perf_counter()
    # A valid witness may cover obligations not used in its construction.
    candidate_coverage = [obligations(case) for case in candidates.values()]
    unexpected = set().union(*candidate_coverage) - required
    assert not unexpected, (
        "Valid candidates escaped the exhaustive witness boundary: "
        f"{len(unexpected)} obligations; {sorted(map(repr, unexpected))[:5]}"
    )
    obligation_ids = {obligation: index for index, obligation in enumerate(required)}
    pool = []
    for case, coverage in zip(candidates.values(), candidate_coverage, strict=True):
        mask = 0
        for obligation in coverage:
            mask |= 1 << obligation_ids[obligation]
        pool.append((case, mask))
    timings["candidate_coverage_precompute_seconds"] = perf_counter() - phase_started
    phase_started = perf_counter()
    uncovered = (1 << len(obligation_ids)) - 1
    selected: list[dict[str, Any]] = []
    rng.shuffle(pool)
    while uncovered:
        best_index = max(
            range(len(pool)), key=lambda index: (pool[index][1] & uncovered).bit_count()
        )
        best, best_cover = pool.pop(best_index)
        gain = best_cover & uncovered
        if not gain:
            raise AssertionError(
                f"Uncovered generated obligations: {uncovered.bit_count()}"
            )
        selected.append(best)
        uncovered &= ~gain
        if budget is not None and len(selected) > budget:
            raise AssertionError(
                f"Covering budget {budget} exhausted with {uncovered.bit_count()} obligations left"
            )
    _compact_model_cases(selected)
    timings["greedy_cover_seconds"] = perf_counter() - phase_started
    exploratory_count = 0
    if heavy:
        for _ in range(8):
            for _attempt in range(100):
                state = {key: rng.choice(values) for key, values in DIMENSIONS.items()}
                if _valid(state)[0] and state not in selected:
                    selected.append(state)
                    exploratory_count += 1
                    break
    rng.shuffle(selected)
    suite = CoveringSuite(
        tuple(selected), required, dict(inputs.excluded), exploratory_count
    )
    if profile:
        import sys

        timings["total_seconds"] = perf_counter() - generation_started
        record = json.dumps(
            {
                "event": "generated_valid_states_profile",
                "seed": seed,
                "heavy": heavy,
                "candidate_count": len(candidates),
                "selected_count": len(selected),
                "obligation_count": len(required),
                "timings": timings,
            },
            sort_keys=True,
        )
        print(record, file=sys.stderr)
        if profile_path := os.environ.get("EOAI_GENERATOR_PROFILE_PATH"):
            profile_file = Path(profile_path)
            profile_file.parent.mkdir(parents=True, exist_ok=True)
            with profile_file.open("a", encoding="utf-8") as stream:
                stream.write(record + "\n")
    return suite
