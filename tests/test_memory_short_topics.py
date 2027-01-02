"""Small-corpus recall through ordinary conversational framing."""

from random import Random

import pytest

from custom_components.extended_openai_conversation_responses.memory import (
    EmbeddingBatch,
    PersistentMemory,
)
from tests.test_memory import FakeStorage
from tests.test_memory_search_performance import _record, _Storage

FACT = "The spare key is under the blue flowerpot"
PRIVATE = "The spare key is in Bob's private safe"
QUESTION = "Where is the spare key?"
REMINDER = "Can you help me recall what we said about this before?"
VARIANTS = (
    QUESTION + " Thanks, you're a star!",
    "Hello there! I hope you slept well. " + QUESTION,
    QUESTION + " I need to make a note.",
    QUESTION + " " + REMINDER,
    f"“{QUESTION}”",
    "Where is the spare key ?",
    "Hello there! " + QUESTION + " I need to make a note. Thank you!",
)


async def _store(contents):
    records = [
        _record(f"m{i:03}", "alice", text, "home") for i, text in enumerate(contents)
    ]
    records.append(_record("private", "bob", PRIVATE, "home"))
    memory = PersistentMemory(_Storage(records), FakeStorage())
    await memory.async_initialize()
    return memory


@pytest.mark.parametrize("size", [1, 2, 5, 20, 200])
@pytest.mark.parametrize("hybrid", [False, True])
async def test_short_topic_recall_matrix(size, hybrid):
    rng = Random("documents:56")
    words = [
        "ladder",
        "radio",
        "fence",
        "suitcase",
        "mirror",
        "pillow",
        "carpet",
        "kettle",
        "bicycle",
        "blanket",
        "drawer",
        "bucket",
    ]
    docs = [FACT]
    for i in range(1, size):
        a, b, c = rng.sample(words, 3)
        docs.append(f"The {a} near the {b} was moved to the {c} on day {i}")
    memory = await _store(docs)

    async def embed(batch):
        # Orthogonal query vectors ensure semantics cannot hide a lexical miss.
        assert all(PRIVATE not in text for text in batch)
        return EmbeddingBatch(
            [[0.0, 1.0] if "?" in text else [1.0, 0.0] for text in batch], "fixture"
        )

    if hybrid:
        memory.set_embedding_provider(embed, "fixture")
    missed = []
    for query in (
        QUESTION,
        *VARIANTS,
        "Where is the passport?",
        "Hello there! Where is my umbrella? Thank you!",
        "Where is the toothbrush? " + REMINDER,
    ):
        vector = await memory.async_prepare_hybrid(["alice"], query) if hybrid else None
        if hybrid:
            assert vector is not None
        expected = [FACT] if query in (QUESTION, *VARIANTS) else []
        for automatic in (False, True):
            hits = await memory.async_search(
                "alice",
                query,
                automatic_recall=automatic,
                allow_fuzzy_only=not automatic,
                hybrid=hybrid,
                query_embedding=vector,
            )
            if [r.content for r in hits] != expected:
                missed.append((query, automatic, [r.memory_id for r in hits]))
    assert not missed


@pytest.mark.parametrize("automatic", [False, True])
async def test_short_topic_precision_and_competition(automatic):
    memory = await _store(
        [
            FACT,
            "A spare tyre is in the shed.",
            "The key ring is brass.",
            "Key spare parts are on the shelf.",
        ]
    )
    for query in VARIANTS:
        hits = await memory.async_search(
            "alice", query, limit=1, automatic_recall=automatic
        )
        assert hits[0].content == FACT
    for query in (
        "Where is the spare key? " + REMINDER,
        "Where is the spare key? Thanks, you\u2019re a star!",
    ):
        assert not await memory.async_search("charlie", query)
        assert not await memory.async_search("alice", query, category="work")
    for distractor in (
        "A spare tyre is in the shed.",
        "The key ring is brass.",
        "Key spare parts are on the shelf.",
        "The spare-key is in the hallway.",
    ):
        other = await _store([distractor])
        assert not await other.async_search(
            "alice",
            QUESTION + " " + REMINDER,
            automatic_recall=automatic,
            allow_fuzzy_only=False,
        )


@pytest.mark.parametrize("identifier", ["A1_B2", "XP-4471", "4471"])
async def test_short_topic_preserves_whole_identifiers(identifier):
    fact = f"The label {identifier} is in drawer seven"
    memory = await _store([fact])
    for automatic in (True, False):
        hits = await memory.async_search(
            "alice",
            f"Where is {identifier}? {REMINDER}",
            automatic_recall=automatic,
            allow_fuzzy_only=False,
        )
        assert [x.content for x in hits] == [fact]
        assert not await memory.async_search(
            "alice",
            f"Where is {identifier}9? {REMINDER}",
            automatic_recall=automatic,
            allow_fuzzy_only=False,
        )


@pytest.mark.parametrize(
    "query",
    [
        "Hi, good morning! Where's our spare key? I'm in a hurry.",
        "Good evening! Where can I find the spare key? I'm getting ready to leave.",
        "Hello there! Spare key. Thank you!",
        "Where do I keep my spare key?! Thanks, you\u2019re a star!",
    ],
)
async def test_other_short_topic_phrasings(query):
    memory = await _store([FACT])
    assert [r.content for r in await memory.async_search("alice", query)] == [FACT]


@pytest.mark.parametrize(
    "subject",
    [
        "spare key for the garage",
        "spare key 3479",
        "spare key not for the shed",
        "spare key or the mailbox code",
        "key",
        "the key",
        "key key",
    ],
)
async def test_incomplete_or_ambiguous_subject_gets_no_exact_bonus(subject):
    memory = await _store([FACT])
    hits = await memory.async_search(
        "alice",
        f"Where is the {subject}? {REMINDER}",
        automatic_recall=True,
        allow_fuzzy_only=False,
    )
    assert not hits


@pytest.mark.parametrize(
    ("subject", "nearby"),
    [
        ("C++ guide", "C guide"),
        ("C# guide", "C++ guide"),
        ("XP-4471+", "XP-4471"),
        ("XP-4471", "XP-4471+"),
    ],
)
async def test_exact_topic_keeps_technical_suffixes(subject, nearby):
    query = f"Where is my {subject}? {REMINDER}"
    match = await _store([f"The {subject} is on the shelf"])
    other = await _store([f"The {nearby} is on the shelf"])
    for automatic in (False, True):
        options = {"automatic_recall": automatic, "allow_fuzzy_only": False}
        assert await match.async_search("alice", query, **options)
        assert not await other.async_search("alice", query, **options)


async def test_dotted_identifier_is_not_a_greeting():
    memory = await _store([FACT])
    assert not await memory.async_search(
        "alice",
        "Hello.spare.key. Thank you!",
        automatic_recall=True,
        allow_fuzzy_only=False,
    )


@pytest.mark.parametrize("size", [1, 2, 3])
@pytest.mark.parametrize(
    "fact,question",
    [
        (FACT, QUESTION),
        (FACT, "What was the spare key again?"),
        (FACT, "Where did I put my spare key?"),
        ("The piano lesson starts at six", "When is the piano lesson?"),
        ("Dr. O'Neill is our family dentist", "Who is our family dentist?"),
    ],
)
async def test_single_question_surrounded_by_narration(size, fact, question):
    memory = await _store(
        [fact, "The garden gate is green", "The oven is electric"][:size]
    )
    for query in (
        "My sister just called and she wants to know. " + question,
        "A question for you: " + question,
        "When I got home, the door was locked. " + question,
        "My sister who lives abroad called. " + question,
        question + " The plumber is standing at the door.",
    ):
        hits = await memory.async_search(
            "alice", query, automatic_recall=True, allow_fuzzy_only=False
        )
        assert [r.content for r in hits] == [fact]


@pytest.mark.parametrize(
    "query",
    [
        "Where did I put my spare key? Who is the owner",
        "Where did I put my spare key? When is the return date",
        "My sister called. Where is the key?",
        "My sister called. Where did I put my key?",
        "My sister called. When is the spare key delivery?",
        "My sister called. Who is the spare key holder?",
        "Where did I put my spare key? Actually I meant my passport.",
        "My sister called. Where is the spare key for the garage?",
        "Where is the spare key? Actually I meant the mailbox code.",
        "Where is the spare key? Where is the mailbox code?",
        "The spare key is missing. Where is the passport?",
    ],
)
async def test_narration_does_not_promote_weak_or_changed_questions(query):
    memory = await _store([FACT])
    assert not await memory.async_search(
        "alice", query, automatic_recall=True, allow_fuzzy_only=False
    )


@pytest.mark.parametrize(
    "fact,subject",
    [
        ("Tom is allergic to hazelnuts", "tom allergic"),
        ("The Wi-Fi password for guests is on the fridge", "wi-fi password guests"),
        ("The café on Mill Lane closes at five", "café mill lane"),
        ("Dr. O'Neill is the family dentist", "o'neill dentist"),
    ],
)
async def test_contextual_recall_matches_full_noncontiguous_subject(fact, subject):
    memory = await _store([fact])
    for framing in ("The builders just arrived. {}", "{} My hands are full."):
        query = framing.format(f"What was the {subject} again?")
        hits = await memory.async_search(
            "alice", query, automatic_recall=True, allow_fuzzy_only=False
        )
        assert [r.content for r in hits] == [fact]
