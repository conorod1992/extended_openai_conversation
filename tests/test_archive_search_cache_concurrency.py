"""Archive search results remain usable when concurrent cache writes contend."""

import asyncio
from dataclasses import replace
from threading import Barrier

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation_archive as archive,
)


@pytest.mark.parametrize("share_turn", [False, True])
async def test_concurrent_search_cache_admission_preserves_accounting(
    monkeypatch, share_turn
):
    """Two workers can compute features even when just one cache slot is available."""
    turn = archive.ArchiveTurn(
        "garden",
        "session",
        None,
        "2026-11-30T12:00:00+00:00",
        "Garden notes",
        "Water the tomatoes",
        True,
    )
    other = turn if share_turn else replace(turn, turn_id="second")
    tokenize = archive._tokens_from_normalized
    computing = Barrier(2, timeout=5)

    def synchronized_tokenize(normalized):
        computing.wait()
        return tokenize(normalized)

    monkeypatch.setattr(archive, "_SEARCH_FEATURES", {})
    monkeypatch.setattr(archive, "_SEARCH_FEATURE_BYTES", 0)
    monkeypatch.setattr(archive, "_SEARCH_CACHE_TURNS", 1)
    monkeypatch.setattr(archive, "_tokens_from_normalized", synchronized_tokenize)
    first, second = await asyncio.gather(
        asyncio.to_thread(archive._search_features, turn),
        asyncio.to_thread(archive._search_features, other),
    )

    assert first == second
    assert first[0] == "garden notes water the tomatoes"
    [(key, (reference, normalized, tokens, size))] = archive._SEARCH_FEATURES.items()
    cached_turn = reference()
    assert cached_turn is turn or cached_turn is other
    assert key == id(cached_turn)
    assert size == archive._SEARCH_FEATURE_BYTES
    assert archive._search_features(cached_turn) == (normalized, tokens) == first
