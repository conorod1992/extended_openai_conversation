"""Management text fallbacks must not widen the agent's retrieval scope."""

from datetime import UTC
import unicodedata

import pytest

from custom_components.extended_openai_conversation_responses.conversation_archive import (
    ArchiveSession,
    ArchiveTurn,
)
from custom_components.extended_openai_conversation_responses.management_history_queries import (
    _archive_search_sync,
)
from tests.test_memory import _memory


def search(texts, query):
    stamp = "2026-01-03T12:00:00+00:00"
    sessions = {}
    turns = {}
    for i, text in enumerate(texts):
        key = str(i)
        sessions[key] = ArchiveSession(
            session_id=key,
            home_assistant_conversation_id=None,
            agent_subentry_id="agent",
            scope_id="user:a",
            scope_type="user",
            scope_source="user",
            source_device_id=None,
            started_at=stamp,
            last_message_at=stamp,
            title=key,
            turn_count=1,
            retention_state="retained",
        )
        turns[key] = [ArchiveTurn(key, key, None, stamp, text, "", True)]
    return _archive_search_sync(
        sessions, turns, "user:a", query, None, None, 0, 10, UTC
    )


@pytest.mark.parametrize(
    ("word", "query"),
    [
        ("contraseña", "contrasena"),
        ("Schlüssel", "Schlussel"),
        ("fenêtre", "fenetre"),
        ("garażu", "garazu"),
        ("κωδικός", "ΚΩΔΙΚΟΣ"),
        ("Iş\u0131k", "IŞIK"),
        ("İstanbul", "istanbul"),
        ("istanbul", "İSTANBUL"),
        ("Καφές", "καφες"),
        ("Cafe\u0301", "cafe"),
    ],
)
async def test_whole_word_fallback_preserves_original_and_excerpt(word, query):
    memory = await _memory()
    await memory.async_add("a", word, "facts", "explicit")
    await memory.async_add("b", query, "facts", "explicit")
    rows, total = await memory.async_browse("a", query)
    assert total == 1 and rows[0].content == word
    text = "earlier " * 150 + word
    [hit] = search([text], query)["results"]

    assert unicodedata.normalize("NFC", word) in hit["excerpt"]


async def test_exact_results_win_and_search_uses_all_terms_across_pages():
    memory = await _memory()
    for owner, text in [
        ("a", "gate lamp"),
        ("a", "lamp at the gate"),
        ("a", "the gate has a broken lamp"),
        ("a", "tailgate lampstand"),
        ("a", "a gate"),
        ("b", "gate lamp"),
    ]:
        await memory.async_add(owner, text, "home", "explicit")
    found = []
    for offset in range(3):
        page, total = await memory.async_browse(
            "a", "gate lamp", limit=1, offset=offset
        )
        assert total == 3
        found.append(page[0].content)
    assert found[0] == "gate lamp"
    assert set(found[1:]) == {"lamp at the gate", "the gate has a broken lamp"}
    assert (await memory.async_browse("a", "lamp, gate"))[1] == 3
    assert (await memory.async_browse("a", "gate garden"))[1] == 0
    assert (await memory.async_browse("a", "gate lamp", offset=3)) == ([], 3)
    assert search(["cafe", "café"], "cafe")["total"] == 1
    assert search(["other", "café"], "cafe")["total"] == 1


@pytest.mark.parametrize(
    ("text", "query"),
    [
        ("défenêtrer", "fenestre"),
        ("contraseñas", "contrasena"),
        ("खोलो", "खेलो"),
        ("ตู", "ตา"),
        ("garażu", "garaz"),
        ("C++", "C#"),
        ("résumé", "resume lamp"),
    ],
)
async def test_no_partial_or_unrelated_fallback(text, query):
    memory = await _memory()
    await memory.async_add("a", text, "facts", "explicit")
    assert await memory.async_browse("a", query) == ([], 0)
    assert not search([text], query)["results"]


@pytest.mark.parametrize(
    ("query", "text"),
    [
        ("front doo", "The front door"),
        ("living room temp", "living room temperature"),
        ("garden gate", "Garden gates"),
        ("the car", "The car's spare key"),
        ("gate lamp", "tailgate lampstand and gate lamps"),
    ],
)
async def test_partial_phrase_as_you_type(query, text):
    memory = await _memory()
    await memory.async_add("a", text, "home", "explicit")
    assert (await memory.async_browse("a", query))[1] == 1


async def test_partial_phrase_ranking_and_boundaries():
    memory = await _memory()
    for text in [
        "gate lamp",
        "gate lamps",
        "lamp at gate",
        "tailgate lampstand",
        "gatehouse lamps",
        "gate broken lamps",
    ]:
        await memory.async_add("a", text, "home", "explicit")
    await memory.async_add("b", "gate lamps", "home", "explicit")
    for offset, expected in enumerate(["gate lamp", "gate lamps", "lamp at gate"]):
        [row], total = await memory.async_browse(
            "a", "gate lamp", limit=1, offset=offset
        )
        assert (row.content, total) == (expected, 3)


@pytest.mark.parametrize(
    ("query", "text"),
    [
        ("door sensor", "back-door sensor"),
        ("lamp battery", "light.porch_lamp battery"),
        ("lamp bat", "light.porch_lamp battery"),
    ],
)
async def test_management_joined_prefix_is_browse_only(query, text):
    from custom_components.extended_openai_conversation_responses.retrieval_text import (
        bounded_phrase,
    )

    memory = await _memory()
    await memory.async_add("a", text, "home", "explicit")
    await memory.async_add("b", text, "home", "explicit")
    [row], total = await memory.async_browse("a", query)
    assert total == 1 and row.content == text
    assert not bounded_phrase(query, text)
    assert await memory.async_browse("a", query[1:]) == ([], 0)
