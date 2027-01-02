"""Shared Unicode word boundaries and lexical terms."""

from collections.abc import Iterable, Sequence
import re
import unicodedata

# These English roots may double their final l before -ing or -ed. Do not
# apply this to genuine -ll roots (call, fill, spell, install, etc.).
_DOUBLED_L_BASES = frozenset(
    {
        "cancel",
        "channel",
        "compel",
        "control",
        "corral",
        "counsel",
        "dial",
        "dispel",
        "excel",
        "expel",
        "extol",
        "fuel",
        "grovel",
        "impel",
        "initial",
        "jewel",
        "label",
        "level",
        "libel",
        "marshal",
        "marvel",
        "model",
        "panel",
        "parcel",
        "patrol",
        "pencil",
        "propel",
        "pummel",
        "quarrel",
        "rebel",
        "relabel",
        "remodel",
        "repel",
        "revel",
        "rival",
        "shovel",
        "signal",
        "spiral",
        "squirrel",
        "surveil",
        "swivel",
        "total",
        "travel",
        "tunnel",
        "unravel",
    }
)

# The undoubled roots are real words, unlike those for pass/fuss/buzz.
_ING_AMBIGUOUS_DOUBLE_BASES = frozenset({"gass", "buss", "quizz"})


# Normalize only established single-l British spellings to the same token as
# their double-l counterparts. Plural -s is handled here too; no new fuzzy
# aliases or alternative retrieval terms are introduced.
_COMMON_L_SPELLING_ALIASES = {
    "distil": "distill",
    "enrol": "enroll",
    "enrolment": "enrollment",
    "fulfil": "fulfill",
    "fulfilment": "fulfillment",
}


# Regular -e verbs need their silent e back after -ed and -ing. This is an
# intentionally small, audited family: blindly appending e turns walked into
# "walke" and creates false matches in retrieval and upsert candidate ranking.
_SILENT_E_VERB_BASES = frozenset(
    {
        "bake",
        "care",
        "change",
        "close",
        "dance",
        "face",
        "hope",
        "like",
        "live",
        "love",
        "move",
        "name",
        "place",
        "save",
        "share",
        "size",
    }
)

# Plurals ending in -ies are normally y forms, but these retain their -ie.
_IE_PLURAL_BASES = frozenset(
    {"movie", "cookie", "brownie", "zombie", "smoothie", "selfie"}
)


def _stem(token: str) -> str:
    """Apply conservative deterministic English suffix normalization."""
    variant = token[:-1] if token.endswith("s") else token
    if canonical := _COMMON_L_SPELLING_ALIASES.get(variant):
        return canonical
    if token.endswith("ies") and token[:-1] in _IE_PLURAL_BASES:
        return token[:-1]
    if len(token) > 4 and token.endswith("ies"):
        return f"{token[:-3]}y"
    if len(token) > 5 and token.endswith("ing"):
        root = token[:-3]
        if (
            len(root) > 3
            and root[-1] == root[-2]
            and (
                root in _ING_AMBIGUOUS_DOUBLE_BASES
                or (root.endswith("ll") and root[:-1] in _DOUBLED_L_BASES)
                or not root.endswith(("ll", "ss", "ff", "zz", "ee"))
            )
        ):
            # The double consonant is evidence of a non-silent-e base:
            # "hopping" is hop, not hope.
            return root[:-1]
        return f"{root}e" if f"{root}e" in _SILENT_E_VERB_BASES else root
    if len(token) > 4 and token.endswith("ed") and not token.endswith("eed"):
        root = token[:-2]
        if (
            len(root) > 3
            and root[-1] == root[-2]
            and (
                root in _ING_AMBIGUOUS_DOUBLE_BASES
                or (root.endswith("ll") and root[:-1] in _DOUBLED_L_BASES)
                or not root.endswith(("ll", "ss", "ff", "zz", "ee"))
            )
        ):
            # Preserve true doubled-consonant roots such as add and call;
            # a doubled ending also distinguishes hopped from hoped.
            return root[:-1]
        return f"{root}e" if f"{root}e" in _SILENT_E_VERB_BASES else root
    if token in {"quizzes", "buses", "gases"}:
        return {"quizzes": "quiz", "buses": "bus", "gases": "gas"}[token]
    if len(token) > 5 and token.endswith(
        ("sses", "ches", "shes", "xes", "zzes", "oes")
    ):
        return token[:-2]
    if len(token) > 4 and token.endswith("s") and not token.endswith("ss"):
        return token[:-1]
    return token


_CJK_RUN = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]+")


# Thai, Lao, Myanmar (including extensions), and Khmer. Match whole
# query text, never score shared letters or detached vowel marks as terms.
_SEA_RUN = re.compile(
    r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\ua9e0-\ua9ff\uaa60-\uaa7f]+"
)


def has_unspaced_script(value: str) -> bool:
    """Whether exact embedded matching may be needed beyond CJK tokenization."""
    return not value.isascii() and _SEA_RUN.search(value) is not None


def word_character_projection(value: str) -> str:
    """Match combining marks attached to letters or digits at their original offsets."""
    if value.isascii():
        return value
    projected = []
    has_base = False
    for char in value:
        if unicodedata.category(char).startswith("M"):
            # An emoji presentation selector after a symbol is no more a word
            # character than the symbol itself. Keep the full span for offsets.
            projected.append("x" if has_base else char)
        else:
            projected.append(char)
            has_base = char.isalnum()
    return "".join(projected)


def word_tokens(value: str, pattern: re.Pattern[str]) -> list[str]:
    """Match a word pattern and return the original text of each match."""
    projected = word_character_projection(value)
    if projected == value:
        return pattern.findall(value)
    return [value[match.start() : match.end()] for match in pattern.finditer(projected)]


def bounded_phrase(phrase: str, text: str) -> bool:
    """Match normalized phrases, including words in unspaced scripts."""
    return phrase_offset(phrase, text) >= 0


def phrase_offset(phrase: str, text: str, *, browse_prefix: bool = False) -> int:
    """Locate a normalized phrase at valid boundaries.

    Inspect every occurrence: an embedded occurrence must not hide a later
    genuine phrase. Only interactive memory browsing accepts a typed prefix after a hyphen
    or underscore. Retrieval and archive search keep strict compound boundaries.
    """
    if not phrase:
        return -1

    def word_edge(char: str) -> bool:
        return (
            char.isalnum()
            or char in "_'-+#"
            or unicodedata.category(char).startswith("M")
        )

    start = text.find(phrase)
    if start < 0:
        return -1
    # Khmer coeng and Myanmar virama join the following consonant.
    embedded_start = bool(_SEA_RUN.fullmatch(phrase[0])) and phrase[0].isalpha()
    embedded_end = bool(_SEA_RUN.fullmatch(phrase[-1])) and (
        phrase[-1].isalpha() or unicodedata.category(phrase[-1]).startswith("M")
    )
    while start >= 0:
        end = start + len(phrase)
        if (
            start == 0
            or _CJK_RUN.fullmatch(phrase[0])
            or (embedded_start and text[start - 1] not in {"\u17d2", "\u1039"})
            or (browse_prefix and text[start - 1] in "-_")
            or not word_edge(text[start - 1])
        ) and (
            browse_prefix
            or end == len(text)
            or _CJK_RUN.fullmatch(phrase[-1])
            or (embedded_end and not unicodedata.category(text[end]).startswith("M"))
            or not word_edge(text[end])
        ):
            return start
        start = text.find(phrase, start + 1)
    return -1


def ordered_term_phrase(phrase: list[str], terms: Sequence[str]) -> bool:
    """Match contiguous whole normalized terms without substring collisions."""
    size = len(phrase)
    return bool(size) and any(
        list(terms[start : start + size]) == phrase
        for start in range(len(terms) - size + 1)
    )


def cjk_terms(value: str) -> set[str]:
    """Index adjacent characters so embedded terms match without spaces."""
    terms: set[str] = set()
    for run in _CJK_RUN.findall(unicodedata.normalize("NFC", value).casefold()):
        terms.update(run)
        terms.update(run[index : index + 2] for index in range(len(run) - 1))
    return terms


_LEXICAL_TOKEN = re.compile(r"\w+(?:[+#]+|(?:['-]\w+)*)", re.UNICODE)


def lexical_tokens(value: str) -> list[str]:
    """Preserve meaningful token punctuation before compound expansion."""
    normalized = unicodedata.normalize("NFC", value).casefold().replace("\u2019", "'")
    return word_tokens(normalized, _LEXICAL_TOKEN)


def lexical_terms(value: str, *, include_spelling_aliases: bool = True) -> list[str]:
    """Keep short identifiers and index compounds alongside their components."""
    return lexical_terms_from_tokens(
        lexical_tokens(value), include_spelling_aliases=include_spelling_aliases
    )


# Established spellings only: arbitrary hyphen removal conflates distinct words.
_HYPHEN_SPELLING_ALIASES = {
    "wi-fi": "wifi",
    "wifi": "wi-fi",
    "e-mail": "email",
    "email": "e-mail",
    "set-up": "setup",
    "setup": "set-up",
}


def lexical_terms_from_tokens(
    tokens: Iterable[str], *, include_spelling_aliases: bool = True
) -> list[str]:
    """Expand already normalized lexical tokens without rescanning their text."""
    terms: list[str] = []
    for token in tokens:
        terms.append(token)
        stem = token[:-2] if token.endswith("'s") else token
        if stem != token:
            terms.append(stem)
        if include_spelling_aliases and (alias := _HYPHEN_SPELLING_ALIASES.get(stem)):
            terms.append(alias)
        if "-" in stem:
            terms.extend(part for part in stem.split("-") if part)
    return terms


# Only for interactive Management searches. Keep stored keys, AI retrieval,
# automatic recall and confirmation identities accent-sensitive.
_BROWSE_ACCENTS = str.maketrans(
    {
        letter: unicodedata.normalize("NFD", letter)[0]
        for letter in "àáâäãåçċèéêëġğìíîïñòóôöõşùúûüýÿżάέήίόύώ"
    }
)
_BROWSE_ACCENTS[ord("\u0131")] = "i"  # Turkish dotless i


def browse_spelling(word: str) -> str:
    """Compare common typing variants without dropping arbitrary combining marks."""
    return word.replace("i\u0307", "i").translate(_BROWSE_ACCENTS)


def browse_terms(query: str) -> set[str]:
    """Only expand ordinary text. Keep identifiers, symbols and quotes literal."""
    query = unicodedata.normalize("NFC", query)
    if not all(char.isalpha() or char.isspace() or char in ",\u0307" for char in query):
        return set()
    return set(lexical_tokens(query))


def browse_variants(terms: set[str]) -> set[str]:
    """Require substantive whole words for a secondary accent search."""
    variants = {browse_spelling(word) for word in terms}
    if any(len(word) < 3 or not word.isalpha() for word in variants):
        return set()
    return variants
