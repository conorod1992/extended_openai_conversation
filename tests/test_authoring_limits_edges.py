"""Cover authored-data admission at YAML alias and JSON scalar boundaries."""

import pytest
from yaml import MappingNode, ScalarNode, SequenceNode

from custom_components.extended_openai_conversation_responses import (
    yaml_serialization as serialization,
)


def test_graph_rejects_an_uncached_child_beyond_configured_depth():
    sequence = "tag:yaml.org,2002:seq"
    leaf = ScalarNode("tag:yaml.org,2002:str", "leaf")
    root = SequenceNode(sequence, [SequenceNode(sequence, [leaf])])
    expansion = serialization._YamlExpansion(
        serialization.YamlLimits(max_depth=2), False
    )
    with pytest.raises(serialization.SerializedDocumentLimit, match="nesting limit"):
        expansion.validate(root)


def test_merge_expansion_stops_at_depth_even_for_individually_shallow_aliases():
    mapping = "tag:yaml.org,2002:map"
    merge = ScalarNode("tag:yaml.org,2002:merge", "<<")
    text = "tag:yaml.org,2002:str"
    previous = MappingNode(mapping, [])
    declarations = [(ScalarNode(text, "base"), previous)]
    for level in range(6):
        previous = MappingNode(mapping, [(merge, previous)])
        declarations.append((ScalarNode(text, f"level{level}"), previous))
    root = MappingNode(mapping, list(reversed(declarations)))
    expansion = serialization._YamlExpansion(
        serialization.YamlLimits(max_depth=6), False
    )
    with pytest.raises(
        serialization.SerializedDocumentLimit, match="YAML merge exceeds"
    ):
        expansion._flattened_entries(root.value[0][1])


def test_excessively_long_json_integer_is_reported_as_invalid_scalar():
    import sys

    digits = sys.get_int_max_str_digits()
    if not digits:
        pytest.skip("This interpreter disables its JSON integer digit limit")
    with pytest.raises(
        serialization.InvalidSerializedDocument, match="Invalid JSON scalar"
    ):
        serialization.load_authored_config("[" + "9" * (digits + 1) + "]")


def test_yaml_composer_recursion_failure_becomes_authored_document_limit(monkeypatch):
    def fail(_loader):
        raise RecursionError("composition exceeded interpreter limit")

    monkeypatch.setattr(serialization._BoundedSafeLoader, "get_checked_node", fail)
    with pytest.raises(serialization.SerializedDocumentLimit, match="nesting limit"):
        serialization.load_authored_config("field: fixture")
