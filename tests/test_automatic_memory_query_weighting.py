"""Test Memory recall framing and its topic and scope gates."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest

from custom_components.extended_openai_conversation_responses.const import (
    CONF_MEMORY_AUTO_RETRIEVE_LIMIT,
    CONF_MEMORY_ENABLED,
)
from custom_components.extended_openai_conversation_responses.continuity import (
    ConversationContinuity,
)
from custom_components.extended_openai_conversation_responses.conversation import (
    _ACTIVE_GUEST_POLICY,
    _ACTIVE_TURN,
    ExtendedOpenAIAgentEntity,
)
from custom_components.extended_openai_conversation_responses.guest_mode import (
    GuestCapabilityPolicy,
)
from custom_components.extended_openai_conversation_responses.memory import (
    _RECALL_REQUEST_FRAMING,
    PersistentMemory,
    _automatic_query_weights,
    _bm25_score,
    _recall_topic,
    _token_list,
)
from custom_components.extended_openai_conversation_responses.scope import user_scope


class _Storage:
    def __init__(self) -> None:
        self.data = None

    async def async_load(self):
        return self.data

    async def async_save(self, data):
        self.data = data


_VERBOSE = (
    "Hey, I was hoping you might kindly please tell me, if you happen "
    "to know or recall, perhaps just remind me which school Emma attends; "
    "I was curious and wondering about it, thanks."
)

_CORE = "Where does Mira keep the cobalt observatory emergency key?"
_PREFIX = "I was hoping you could help me remember something we discussed previously. "
_SUFFIX = " Please tell me what you remember, as I cannot recall the details right now."


@pytest.mark.parametrize("automatic_recall", [False, True])
async def test_paired_reminder_clauses_keep_only_the_strong_topic(automatic_recall):
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    target = "The Avery violet station badge is in the locked lower drawer."
    for user, fact in (
        ("alice", target),
        ("alice", "Avery collects violet pigments."),
        ("alice", "The station sells day passes."),
        ("alice", "Observatory visitor badges are yellow."),
        ("bob", "The Avery violet station badge is in the red cabinet."),
    ):
        await memory.async_add(user, fact, "general", "explicit")

    question = "Where is the Avery violet station badge?"
    prefix = "When you have a moment, could you help me think back to this?"
    suffix = "Could you tell me what you remember about that?"
    options = {"automatic_recall": automatic_recall, "allow_fuzzy_only": False}
    bare = await memory.async_search("alice", question, **options)
    assert bare[0].content == target
    framed = f"{prefix} {question} {suffix}"
    assert _RECALL_REQUEST_FRAMING.sub("", framed) == question
    framed_matches = await memory.async_search("alice", framed, **options)
    assert [item.content for item in framed_matches] == [target]
    for query in (
        f"{prefix} Where is Avery's turquoise compass? {suffix}",
        f"{prefix} {suffix}",
    ):
        assert not await memory.async_search("alice", query, **options)
    assert not await memory.async_search("charlie", framed, **options)

    topic_bearing = "Could you tell me what you remember about that violet station badge?"
    assert _RECALL_REQUEST_FRAMING.sub("", topic_bearing) == topic_bearing


@pytest.mark.parametrize("automatic_recall", [False, True])
async def test_last_time_we_spoke_reminder_preserves_lexical_recall(automatic_recall):
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    target = "The Avery violet station badge is in the locked lower drawer."
    for user, fact in (
        ("alice", target),
        ("alice", "Avery collects violet pigments."),
        ("alice", "The station sells day passes."),
        ("alice", "Observatory visitor badges are yellow."),
        ("bob", "The Avery violet station badge is in the red cabinet."),
    ):
        await memory.async_add(user, fact, "general", "explicit")

    question = "Where is the Avery violet station badge?"
    clause = "Can you remind me what we went over the last time we spoke?"
    options = {"automatic_recall": automatic_recall, "allow_fuzzy_only": False}
    bare = await memory.async_search("alice", question, **options)
    assert bare[0].content == target
    for framed in (f"{clause} {question}", f"{question} {clause}"):
        matches = await memory.async_search("alice", framed, **options)
        assert [item.content for item in matches] == [target]
        assert _RECALL_REQUEST_FRAMING.sub("", framed) == question

    assert not await memory.async_search("alice", clause, **options)
    assert not await memory.async_search(
        "alice", f"{clause} Where is the turquoise compass?", **options
    )
    assert not await memory.async_search("charlie", f"{clause} {question}", **options)
    assert [
        item.content
        for item in await memory.async_search("bob", f"{clause} {question}", **options)
    ] == ["The Avery violet station badge is in the red cabinet."]

    topic_bearing = clause[:-1] + " about the Avery violet station badge?"
    assert _RECALL_REQUEST_FRAMING.sub("", topic_bearing) == topic_bearing


@pytest.mark.parametrize("automatic_recall", [False, True])
async def test_standalone_reminder_request_preserves_topic_matches(automatic_recall):
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    target = "The Selene indigo laboratory envelope is in the locked lower drawer."
    for user, fact in (
        ("alice", target),
        ("alice", "Selene catalogues indigo dyes."),
        ("alice", "Envelopes are available at reception."),
        ("bob", "The Selene indigo laboratory envelope is in the red cabinet."),
    ):
        await memory.async_add(user, fact, "general", "explicit")

    question = "Where is the Selene indigo laboratory envelope?"
    reminder = "I would appreciate a quick reminder of something from before"
    refresher = "Can you give me a little refresher on something we covered earlier?"
    brief_refresher = (
        "I would appreciate a brief refresher about something from earlier."
    )
    short = await memory.async_search(
        "alice", question, automatic_recall=automatic_recall, allow_fuzzy_only=False
    )
    assert short[0].content == target
    clauses = (
        "Could you jog my memory and help me think of what we discussed?",
        "Can you help me recall what we said about this before?",
    )
    def variants(clause, topic):
        return (
            f"{clause} {topic}",
            f"{topic} {clause}",
            f"{clause.removesuffix('?')} {topic}",
            f"{topic.removesuffix('?')}, {clause}",
        )

    for query in (
        *(variant for clause in clauses for variant in variants(clause, question)),
        f"{question} {reminder}.",
        f"{reminder}: {question}",
        f"Please help me remember something we discussed previously. {question} "
        "Please recall the details right now.",
        f"If you have a moment, would you mind refreshing my memory? {question}",
        f"{question} Please remind me when you have a moment.",
        f"When you have a moment, could you help me think back to this? {question} "
        "I just want to remember, if you can help.",
        f"{question.removesuffix('?')} I\u2019d appreciate a reminder about something from before",
        f"{refresher} {question}",
        f"{question} {refresher}",
        f"{brief_refresher} {question}",
    ):
        results = await memory.async_search(
            "alice", query, automatic_recall=automatic_recall, allow_fuzzy_only=False
        )
        assert [item.content for item in results] == [target]

    for query in (
        *clauses,
        *(variant for clause in clauses for variant in variants(clause, "Where is Selene's turquoise compass?")),
        reminder,
        refresher,
        f"{refresher} Where is Selene's turquoise compass?",
        f"{reminder}: where is Selene's turquoise compass?",
        "Please help me remember something we discussed previously. "
        "Where is Selene's turquoise compass? Please recall the details right now.",
    ):
        assert not await memory.async_search(
            "alice", query, automatic_recall=automatic_recall, allow_fuzzy_only=False
        )

    embedded_topic = (
        "Can you give me a little refresher on something we covered earlier "
        "about the Selene indigo laboratory envelope?"
    )
    assert _RECALL_REQUEST_FRAMING.sub("", embedded_topic) == embedded_topic
    for clause in clauses:
        topic_bearing = clause[:-1] + " regarding the Selene indigo envelope?"
        assert _RECALL_REQUEST_FRAMING.sub("", topic_bearing) == topic_bearing
        results = await memory.async_search(
            "bob", f"{question} {clause}", automatic_recall=automatic_recall, allow_fuzzy_only=False
        )
        assert [item.content for item in results] == [
            "The Selene indigo laboratory envelope is in the red cabinet."
        ]


@pytest.mark.parametrize("automatic_recall", [False, True])
async def test_retained_reminder_variants_preserve_the_scoped_topic(automatic_recall):
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    target = "Avery amber harbor permit: cedar cabinet, locker 44."
    for owner, fact in (
        ("alice", target),
        ("alice", "Avery: permit calendar inventory."),
        ("bob", "Avery amber harbor permit: private cabinet, locker 91."),
    ):
        await memory.async_add(owner, fact, "general", "explicit")

    plain = "Where is the Avery amber harbor permit?"
    remind = "Could you remind me about something we talked about earlier?"
    ask_again = "Let me ask again about something I would like to remember."
    recall = "Can you recall what I mentioned before and tell me about it?"
    thanks = "I would appreciate a reminder, thank you."
    options = {
        "automatic_recall": automatic_recall,
        "allow_fuzzy_only": not automatic_recall,
    }

    for query in (
        plain,
        f"{remind} {plain}",
        f"{plain} {thanks}",
        f"{ask_again} {plain} {thanks}",
        f"{recall} {plain} I just want to remember, if you can help.",
    ):
        matches = await memory.async_search("alice", query, **options)
        assert [item.content for item in matches] == [target], query
        assert not await memory.async_search("charlie", query, **options)

    for query in (
        f"{ask_again} Where is the Avery turquoise compass? {thanks}",
        f"{ask_again} {thanks}",
        f"{recall} Where is the silver badge? {thanks}",
    ):
        assert not await memory.async_search("alice", query, **options), query


_RECALL = "Can you help me recall what we said about this before"
_STANDALONE = "Could you remind me about something we talked about earlier"
_REMINDER = "I'd appreciate a quick reminder of something from before"
_ENDINGS = (
    "?!", "??", "!!", "...", "? \n!", "…", "\uff1f\uff01", "。", "؟", "?!”", '?"', "…»"
)


@pytest.mark.parametrize("automatic_recall", [False, True])
@pytest.mark.parametrize("hybrid", [False, True], ids=["lexical", "hybrid-fallback"])
@pytest.mark.parametrize(
    ("question", "target", "distractors"),
    [
        (
            "Where are the spare garage keys?",
            "The spare garage keys are in the kitchen drawer.",
            (),
        ),
        (
            "When did we replace the upstairs air filter?",
            "We replaced the upstairs air filter in June.",
            ("Upstairs is warm.", "The coffee filter is paper."),
        ),
        (
            "What is the favourite food of Luna?",
            "The favourite food of Luna is chicken.",
            ("Luna is a cat.", "Cat food is in the pantry."),
        ),
    ],
    ids=["keys", "filter", "food"],
)
async def test_reminder_punctuation_preserves_scoped_recall(
    automatic_recall, hybrid, question, target, distractors
):
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    for fact in (target, *distractors):
        await memory.async_add("alice", fact, "general", "explicit")
    await memory.async_add("bob", f"Private note: {target}", "general", "explicit")
    options = {
        "automatic_recall": automatic_recall,
        "allow_fuzzy_only": not automatic_recall,
        "hybrid": hybrid,
    }

    async def search(query):
        results = await memory.async_search("alice", query, **options)
        return [item.content for item in results]

    for clause in (_RECALL, _STANDALONE, _REMINDER):
        baseline = await search(f"{question} {clause}?")
        assert baseline == [target]
        for ending in _ENDINGS:
            assert await search(f"{question} {clause}{ending}") == baseline
            assert not await search(f"Where is the turquoise compass? {clause}{ending}")
            assert not await search(f"{clause}{ending}")


@pytest.mark.parametrize("ending", _ENDINGS)
def test_reminder_punctuation_only_affects_recognized_edges(ending):
    topic = 'Where is "Garage.A-7?!" stored, not Garage.A-8?'
    for clause in (_RECALL, _STANDALONE, _REMINDER):
        framed = f"{clause}{ending}"
        assert _recall_topic(f"{framed} {topic}") == topic
        assert _recall_topic(f"{topic} {framed}") == topic
        separator = topic[:-1] + ending
        assert _recall_topic(f"{separator} {framed}") == separator
        assert _recall_topic(f"{_STANDALONE}… {framed} {topic} {_RECALL}?!") == topic
        assert _recall_topic(f"{_RECALL}?! {framed}") == ""
        for query in (
            f"{topic} {clause} about the old key{ending}",
            f"{topic} {clause}, but only before the move{ending}",
            f"{topic} {clause}{ending} Was it moved yesterday?",
            f'Did she write "{clause}{ending}" in the letter?',
        ):
            assert _recall_topic(query) == query
    assert _recall_topic(f"{topic[:-1]}, {_RECALL}{ending}") == topic[:-1]
    for query in (
        f"{topic} I wouldn't appreciate a reminder of something from before{ending}",
        f"{topic} Please don't recall the details right now{ending}",
    ):
        assert _recall_topic(query) == query


def test_reminder_keeps_leading_topic_punctuation_and_quoted_content():
    for topic in (".env file location?", "!important setting?", '"Garage.A-7?!"'):
        assert _recall_topic(f"{_RECALL}? ! {topic}") == topic
    quoted = f'Where was the sign saying "{_RECALL}?!"'
    assert _recall_topic(quoted) == quoted
    assert _recall_topic(f"{quoted} {_STANDALONE}…") == quoted
    for query in (
        f'Did she write "Where are the keys? {_RECALL}?!"',
        f"Did she write 'Where are Luna's keys? {_RECALL}?!'",
        f"Did she write \u2018Where are Luna\u2019s keys? {_RECALL}?!\u2019",
        f"Did she write “Where are the keys? {_STANDALONE}…”",
        f"Do not repeat «Where are the keys? {_REMINDER}?!»",
    ):
        assert _recall_topic(query) == query
        assert _recall_topic(f"{query} {_RECALL}?!") == query
        assert _recall_topic(f"{query} {_STANDALONE}?") == query


def test_reminder_preserves_quoted_messages_after_colons():
    for separator in (":", "\uff1a"):
        quoted = f'Note{separator}"Where are the spare garage keys? {_RECALL}?!"'
        assert _recall_topic(quoted) == quoted
        assert _recall_topic(f"{quoted} {_STANDALONE}…") == quoted


def test_reminder_punctuation_long_runs_and_near_misses():
    topic = "Where are the spare garage keys?"
    framing = f"{_RECALL}{'? ' * 900}!"
    assert _recall_topic(f"{topic} {framing}") == topic
    for query in (f"{topic} {framing} no", f"{topic} {_RECALL}{' ' * 1900}later"):
        assert _recall_topic(query) == query


def test_extended_reminder_framing_keeps_qualifiers_and_needs_a_topic():
    lead = "Could you remind me about something we talked about earlier"
    tail = "I would appreciate a reminder, thank you"
    topic = "Where was the amber permit before it moved?"
    legacy = "Please recall the details right now."
    assert _recall_topic(f"{lead}? {topic} {tail}.") == topic
    assert _recall_topic(f"{lead}? {lead}? {topic} {tail}. {tail}.") == topic
    assert _recall_topic(f"{lead}? {legacy} {topic} {legacy} {tail}.") == topic
    for query in (f"{lead}? {tail}.", f"{legacy} {tail}.", f"{lead}? {legacy}"):
        assert _recall_topic(query) == ""
    for query in (
        f"{lead} about the revoked permit?",
        f"{lead}, specifically where we kept it before the move?",
        f"{topic} {tail}, specifically for the revoked permit.",
        f'Did she say "{tail}" in the letter?',
    ):
        assert _recall_topic(query) == query


@pytest.mark.parametrize("automatic_recall", [False, True])
async def test_stacked_reminder_clauses_do_not_promote_framing_matches(automatic_recall):
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    for fact in (
        "The maintenance programme was covered earlier in the training refresher.",
        "The rescue diver previously discussed bronze coral in the museum.",
        "A cabin got chilly as the moment seemed to pass.",
        "Staff should recall details about the inspection right now.",
        "The same thing discussed before was part of the drill.",
    ):
        await memory.async_add("alice", fact, "general", "explicit")

    lead = "When you have a moment, could you help me think back to this?"
    middle = "Can you give me a little refresher on something we covered earlier?"
    tail = "Let me ask again about something I would like to remember."
    for query in (
        f"{lead} {middle}",
        f"{middle} {lead}",
        f"{lead} {middle} {tail}",
        f"{lead} {middle} {tail.removesuffix('.')}",
    ):
        matches = await memory.async_search(
            "alice", query, automatic_recall=automatic_recall,
            allow_fuzzy_only=not automatic_recall,
        )
        assert not matches
        assert _recall_topic(query) == ""


@pytest.mark.parametrize("automatic_recall", [False, True])
async def test_stacked_legacy_reminders_preserve_topic(automatic_recall):
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    target = (await memory.async_add(
        "alice", "Avery amber harbor permit: cedar cabinet, locker 44.", "general", "explicit"
    ))["memory"]["memory_id"]
    await memory.async_add("alice", "Avery: permit calendar inventory.", "general", "explicit")
    lead = "When you have a moment, could you help me think back to this?"
    middle = "Can you give me a little refresher on something we covered earlier?"
    question = "Where is the Avery amber harbor permit?"
    for first, second in ((lead, middle), (middle, lead)):
        query = f"{first} {second} {question}"
        assert _recall_topic(query) == question
        matches = await memory.async_search(
            "alice", query, automatic_recall=automatic_recall, allow_fuzzy_only=not automatic_recall
        )
        assert [m.memory_id for m in matches] == [target]


async def test_phrase_discount_preserves_admitted_score_with_surviving_anchors():
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    target = (
        await memory.async_add(
            "alice",
            "We discussed previously that Mira's emergency key is in locker 47.",
            "general",
            "explicit",
        )
    )["memory"]["memory_id"]
    query = (
        "Please tell me something we discussed previously about Mira's emergency key? "
        "For clarity please remind me of the exact location and identification, thanks."
    )
    assert [
        item.memory_id
        for item in await memory.async_search(
            "alice", query, automatic_recall=True, allow_fuzzy_only=False
        )
    ] == [target]
    assert await memory.async_search("alice", query, allow_fuzzy_only=False) == []
    assert await memory.async_search("bob", query, automatic_recall=True) == []


async def test_phrase_weighting_retains_preexisting_admissions_in_competing_corpus(
    monkeypatch,
):
    from custom_components.extended_openai_conversation_responses import (
        memory as implementation,
    )

    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    for fact in (
        "We discussed previously that Mira's emergency key is in locker 47.",
        "Mira's key was previously stored in locker 47.",
        "Mira keeps the cobalt observatory emergency key in locker 47.",
        "Nora's emergency key is in locker 28.",
        "We discussed previously that the office closes at sunset.",
        "The family dog is called Oscar.",
    ):
        await memory.async_add("alice", fact, "general", "explicit")
    original_weights = implementation._automatic_query_weights
    for query in (
        "Please tell me something we discussed previously about Mira's key?",
        "Please tell me something we discussed previously about Mira's emergency key? "
        "For clarity please remind me of the exact location and identification, thanks.",
        _PREFIX + "If you happen to know, " + _CORE + _SUFFIX,
    ):
        with monkeypatch.context() as baseline:
            baseline.setattr(
                implementation,
                "_automatic_query_weights",
                lambda terms, **kwargs: original_weights(terms, composed_framing=False),
            )
            previous = await memory.async_search(
                "alice", query, automatic_recall=True, allow_fuzzy_only=False, limit=50
            )
        current = await memory.async_search(
            "alice", query, automatic_recall=True, allow_fuzzy_only=False, limit=50
        )
        assert {item.memory_id for item in previous} <= {
            item.memory_id for item in current
        }


@pytest.mark.parametrize("previously_eligible", [True, False])
async def test_phrase_discount_preserves_previous_gate(previously_eligible):
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    target = (
        await memory.async_add(
            "alice",
            (
                "Mira's key was previously stored in locker 47."
                if previously_eligible
                else "Mira's key was stored in locker 47."
            ),
            "general",
            "explicit",
        )
    )["memory"]["memory_id"]
    query = "Please tell me something we discussed previously about Mira's key?"
    assert [
        item.memory_id
        for item in await memory.async_search(
            "alice", query, automatic_recall=True, allow_fuzzy_only=False
        )
    ] == ([target] if previously_eligible else [])
    assert await memory.async_search("alice", query, allow_fuzzy_only=False) == []
    assert await memory.async_search("bob", query, automatic_recall=True) == []


@pytest.mark.parametrize("density", [0, 3, 7])
async def test_composed_recall_framing_retains_strong_fact_and_precision(density):
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    fact = "Mira keeps the cobalt observatory emergency key in locker 47."
    target = (await memory.async_add("alice", fact, "general", "explicit"))["memory"][
        "memory_id"
    ]
    for text in (
        "Mira keeps the cobalt observatory visitor key in locker 12.",
        "Nora keeps the cobalt observatory emergency key in locker 28.",
        "Mira keeps the saffron greenhouse emergency key in locker 35.",
        "Mira enjoys swimming in the mornings.",
        "The office is closed on Wednesdays.",
        "The family dog is called Oscar.",
        "The home lights switch on at sunset.",
    )[:density]:
        await memory.async_add("alice", text, "general", "explicit")
    await memory.async_add("bob", fact, "general", "explicit")
    for query in (
        _CORE,
        _PREFIX + _CORE,
        _CORE + _SUFFIX,
        _PREFIX + "If you happen to know, " + _CORE + _SUFFIX,
    ):
        explicit = await memory.async_search("alice", query, allow_fuzzy_only=False)
        recalled = await memory.async_search(
            "alice", query, automatic_recall=True, allow_fuzzy_only=False, limit=1
        )
        assert [item.memory_id for item in recalled] == [target]
        assert (
            await memory.async_search("alice", query, allow_fuzzy_only=False)
            == explicit
        )
        assert await memory.async_search("charlie", query, automatic_recall=True) == []
    unrelated = _PREFIX + "Explain volcanic basalt lithology." + _SUFFIX
    assert (
        await memory.async_search(
            "alice", unrelated, automatic_recall=True, allow_fuzzy_only=False
        )
        == []
    )


def test_recall_phrase_words_remain_distinguishing_outside_phrases():
    weights = _automatic_query_weights(
        _token_list(
            "Please tell me previously recorded details for the right emergency key now, not locker 47"
        )
    )
    assert weights is not None
    for term in _token_list("previously details right now not locker 47"):
        assert weights[term] == 1.0
    composed = _automatic_query_weights(_token_list(_PREFIX + _CORE + _SUFFIX))
    assert composed is not None
    for term in _token_list("could cannot Mira cobalt observatory emergency key"):
        assert composed[term] == 1.0
    repeated = _automatic_query_weights(
        _token_list(
            _PREFIX
            + "Which details were previously recorded for Mira's emergency key?"
            + _SUFFIX
        )
    )
    assert repeated is not None
    for term in _token_list("details previously"):
        assert repeated[term] == 1.0


async def _populated():
    memory = PersistentMemory(_Storage())
    await memory.async_initialize()
    created = await memory.async_add(
        "alice", "Emma attends St Brigid's National School.", "education", "explicit"
    )
    return memory, created["memory"]["memory_id"]


async def test_automatic_recall_recovers_verbose_question_without_changing_tool_search():
    memory, target = await _populated()
    # Reproduce the original lexical-threshold miss on the exact same corpus.
    assert await memory.async_search("alice", _VERBOSE) == []
    recalled = await memory.async_search(
        "alice", _VERBOSE, automatic_recall=True, allow_fuzzy_only=False
    )
    assert [record.memory_id for record in recalled] == [target]
    assert await memory.async_search("alice", _VERBOSE, allow_fuzzy_only=False) == []


async def test_automatic_recall_retains_short_and_padding_only_search_contracts():
    memory, _ = await _populated()
    for query in ("Emma school", "please tell me", "hi perhaps just kindly please"):
        normal = await memory.async_search("alice", query)
        automatic = await memory.async_search("alice", query, automatic_recall=True)
        assert automatic == normal
        assert _automatic_query_weights(_token_list(query)) is None


async def test_automatic_recall_keeps_controls_negations_names_identifiers_numbers():
    terms = _token_list(
        "Please could you tell me about Emma not disabling device a1_b2 in room 204?"
    )
    weights = _automatic_query_weights(terms)
    assert weights is not None
    for term in ("could", "emma", "not", "disabl", "device", "a1_b2", "204"):
        assert weights[term] == 1.0
    assert weights["please"] < 1.0
    assert weights["you"] < 1.0
    # Control/negation tokens remain full weight even in long polite requests.
    assert weights["not"] == 1.0
    framed = _automatic_query_weights(_token_list(_VERBOSE))
    assert framed is not None
    for control in ("might", "if", "or"):
        assert framed[control] == 1.0
    assert framed["was"] == framed["hope"] == framed["happen"] == 0.03


def test_automatic_query_bm25_weights_numerator_and_denominator_together():
    query = _token_list(_VERBOSE)
    weights = _automatic_query_weights(query)
    assert weights is not None
    tf = ("emma", "attend", "school")
    df = dict.fromkeys(query, 1)
    old = _bm25_score(query, tf, df, 1, float(len(tf)))
    new = _bm25_score(query, tf, df, 1, float(len(tf)), query_weights=weights)
    assert 0 < old < new < 1
    compound = _automatic_query_weights(
        _token_list("Hey please tell me which school Emma attends in carlow-city?")
    )
    assert compound is not None
    assert compound["carlow-city"] < 1
    assert compound["carlow"] < 1


async def test_first_turn_bundle_retrieval_and_followup_keep_original_selection():
    memory, target = await _populated()
    entity = object.__new__(ExtendedOpenAIAgentEntity)
    entity._memory = memory
    entity._continuity = ConversationContinuity("agent")
    entity.subentry = SimpleNamespace(
        data={CONF_MEMORY_ENABLED: True, CONF_MEMORY_AUTO_RETRIEVE_LIMIT: 3}
    )
    context = SimpleNamespace(context=SimpleNamespace(user_id="alice"))
    scope_token = _ACTIVE_TURN.set(
        replace(_ACTIVE_TURN.get(), scope=user_scope("alice", source="test"))
    )
    session_token = _ACTIVE_TURN.set(
        replace(_ACTIVE_TURN.get(), memory_session=("verbose:auto", 5))
    )
    policy_token = _ACTIVE_GUEST_POLICY.set(GuestCapabilityPolicy.unrestricted())
    try:
        first = await entity._async_select_memories(context, _VERBOSE)
        assert [record.memory_id for record in first] == [target]
        followup = await entity._async_select_memories(context, "Unrelated question")
        assert [record.memory_id for record in followup] == [target]
    finally:
        _ACTIVE_GUEST_POLICY.reset(policy_token)
        _ACTIVE_TURN.reset(session_token)
        _ACTIVE_TURN.reset(scope_token)


async def test_verbose_irrelevant_query_is_not_admitted_as_related():
    memory, _ = await _populated()
    unrelated = _VERBOSE.replace(
        "school Emma attends", "favourite colour Oliver prefers"
    )
    assert (
        await memory.async_search(
            "alice", unrelated, automatic_recall=True, allow_fuzzy_only=False
        )
        == []
    )
    assert (
        await memory.async_search(
            "other-user", _VERBOSE, automatic_recall=True, allow_fuzzy_only=False
        )
        == []
    )


async def test_automatic_query_corpus_improves_recall_without_new_single_anchor_false_positives():
    memory, target = await _populated()
    unrelated = (
        "Emma enjoys swimming in the mornings.",
        "Emma drives a blue electric car.",
        "Oliver attends St Patrick's Secondary School.",
        "School holiday dates are announced in September.",
        "The office is closed on Wednesdays.",
        "The family dog is called Oscar.",
        "St Brigid's National School is in Carlow.",
        "The home lights switch on at sunset.",
    )
    for text in unrelated:
        await memory.async_add("alice", text, "personal", "explicit")
    old = await memory.async_search("alice", _VERBOSE, limit=50, allow_fuzzy_only=False)
    new = await memory.async_search(
        "alice", _VERBOSE, limit=50, allow_fuzzy_only=False, automatic_recall=True
    )
    baseline = {item.memory_id for item in old}
    weighted = {item.memory_id for item in new}
    assert target in weighted
    # Reweighting cannot newly admit a memory on Emma's name alone or on
    # "school" alone, even when those words have high IDF in a larger corpus.
    assert weighted - baseline <= {target}
    # Existing explicit-search results must remain eligible; an empty baseline
    # is valid and is exactly the verbose-query defect we are fixing.
    assert baseline <= weighted
