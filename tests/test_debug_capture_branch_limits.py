"""Cover recorder behavior for unusual provider data and late capture invalidation."""

from custom_components.extended_openai_conversation_responses import debug
from tests.test_debug_recorder_contracts import _begin


def test_mapping_with_nontext_keys_respects_the_remaining_capture_budget():
    budget = debug._CaptureBudget(128)
    assert (
        debug._jsonable({42: "private details", "another": "value"}, budget=budget)
        == {}
    )
    assert budget.truncated and budget.remaining == 0


def test_nested_function_schema_alternatives_preserve_parameter_names_as_metadata():
    trace = _begin(debug.DebugManager())
    body = {
        "tools": [
            {
                "type": "function",
                "name": "lookup",
                "parameters": {
                    "type": "object",
                    "anyOf": [
                        {"properties": {"api_key": {"type": "string"}}},
                        {"properties": {"count": {"type": "integer"}}},
                    ],
                },
            }
        ],
    }
    request = trace.start_provider_request("responses", (), body)
    parameters = request.as_dict()["request"]["kwargs"]["tools"][0]["parameters"]
    assert parameters["anyOf"][0]["properties"]["api_key"] == {"type": "string"}
    assert parameters["anyOf"][1]["properties"]["count"] == {"type": "integer"}


async def test_retired_trace_leaves_new_iterator_owned_by_its_provider():
    manager = debug.DebugManager()
    trace = _begin(manager)
    request = trace.start_provider_request("responses", (), {})

    async def events():
        yield {"type": "response.output_text.delta", "delta": "visible"}

    class IterableResponse:
        def __aiter__(self):
            return events()

    wrapped = debug._DebugAsyncStream(IterableResponse(), request)
    manager.clear()
    [event] = [item async for item in wrapped]
    assert event["delta"] == "visible"
    assert not request.response_events
