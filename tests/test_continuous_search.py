"""Unspaced words must be retrieved intact without scoring common letters."""

import pytest

from custom_components.extended_openai_conversation_responses import (
    conversation_archive,
)
from custom_components.extended_openai_conversation_responses.knowledge import (
    CHUNK_SIZE,
)
from custom_components.extended_openai_conversation_responses.management_history_queries import (
    archive_search_page,
)
from custom_components.extended_openai_conversation_responses.memory import (
    PersistentMemory,
)
from custom_components.extended_openai_conversation_responses.scope import user_scope
from custom_components.extended_openai_conversation_responses.temporary_memory import (
    TemporaryMemory,
)
from tests.test_conversation_archive import _archive
from tests.test_knowledge import _library
from tests.test_memory import FakeStorage
from tests.test_temporary_memory import Storage, future

EXAMPLES = [
    ("รหัสประตูสวนอยู่ใต้โคมไฟ", "ประตู"),
    ("กุญแจบ้านอยู่ในกล่องสีแดง", "กุญแจ"),
    ("ລະຫັດປະຕູສວນຢູ່ກ້ອງໂຄມໄຟ", "ປະຕູ"),
    ("លេខកូដទ្វារសួននៅក្រោមចង្កៀង", "ទ្វារ"),
    ("ဥယျာဉ်တံခါးကုဒ်သည်မီးအိမ်အောက်တွင်ရှိသည်", "တံခါး"),
]


@pytest.mark.parametrize("text,word", EXAMPLES)
async def test_memory_word_inside_sentence(text, word):
    memory = PersistentMemory(FakeStorage())
    await memory.async_initialize()
    await memory.async_add("alice", text, "home", "explicit")
    for automatic in (True, False):
        [match] = await memory.async_search(
            "alice", word, automatic_recall=automatic, allow_fuzzy_only=False
        )
        assert match.content == text
    assert not await memory.async_search("bob", word)
    assert not await memory.async_search("alice", word + word)


@pytest.mark.parametrize("text,word", EXAMPLES)
async def test_knowledge_content_and_metadata(text, word):
    library = await _library()
    sources = [
        await library.async_create("Manual", "", text),
        await library.async_create(text, "", "Title only"),
        await library.async_create("Guide", text, "Description only"),
    ]
    assert {hit.source_id for hit in await library.async_search(word)} == {
        source.source_id for source in sources
    }
    [hit] = await library.async_search(word, source_ids=[sources[0].source_id])
    assert hit.source_id == sources[0].source_id
    assert not await library.async_search(word + word)


@pytest.mark.parametrize("text,word", EXAMPLES)
async def test_archive_word_inside_long_turn(text, word):
    archive = await _archive()
    session = await archive.async_begin_session(
        "device",
        user_scope("alice", source="authenticated_user"),
        "history",
        archive_enabled=True,
        shared_archive_enabled=False,
        inactivity_minutes=30,
    )
    content = "ß cafe\u0301 " + "กอ" * 300 + text
    await archive.async_record_turn(
        session.session_id,
        run_id="run",
        user_text=content,
        assistant_text="OK",
        successful=True,
    )
    [match] = (await archive.async_search("user:alice", word))["results"]
    assert word in match["excerpt"]
    [panel_hit] = (await archive_search_page(archive, "user:alice", word))["results"]
    assert panel_hit["excerpt"] == match["excerpt"]
    assert not (await archive_search_page(archive, "user:alice", word + word))[
        "results"
    ]
    assert conversation_archive._excerpt_with_match(content, word)[1] == content.index(
        word
    )
    assert not (await archive.async_search("user:alice", word + word))["results"]
    assert not (await archive.async_search("user:bob", word))["results"]


async def test_knowledge_overlap_preserves_unspaced_word():
    library = await _library()
    text = "ก" * (CHUNK_SIZE - 2) + "ประตู" + "ข" * CHUNK_SIZE
    source = await library.async_create("Manual", "", text)
    [match] = await library.async_search("ประตู")
    assert match.source_id == source.source_id
    assert "ประตู" in match.excerpt


async def test_missing_vowel_does_not_match_through_fuzzy_or_catalog_search():
    memory = PersistentMemory(FakeStorage())
    await memory.async_initialize()
    await memory.async_add("alice", "ประตู", "home", "explicit")
    assert not await memory.async_search("alice", "ประต")
    library = await _library()
    source = await library.async_create("รหัสประตูสวน", "", "Note")
    assert not (await library.async_catalog("ประต"))["sources"]
    assert (await library.async_catalog("ประตู"))["sources"]
    await library.async_update(source.source_id, title="Note")
    assert not await library.async_search("ประตู")


@pytest.mark.parametrize("word,partial", [("ประตู", "ประต"), ("ตู้", "ตู")])
async def test_chunk_cut_before_combining_mark_cannot_create_a_match(word, partial):
    library = await _library()
    text = "ก" * (CHUNK_SIZE - len(partial)) + word + "ข" * CHUNK_SIZE
    await library.async_create("Manual", "", text)
    assert not await library.async_search(partial)
    [hit] = await library.async_search(word)
    assert word in hit.excerpt


@pytest.mark.parametrize("text,word", EXAMPLES)
async def test_temporary_word_inside_sentence(text, word):
    memory = TemporaryMemory(Storage())
    await memory.async_add_owned("user:alice", text, future())
    [match] = await memory.async_search(word, owner_scope_id="user:alice")
    assert match.content == text
    assert not await memory.async_search(word, owner_scope_id="user:bob")
