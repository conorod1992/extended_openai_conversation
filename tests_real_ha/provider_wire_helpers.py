"""SDK wire fixtures shared with independent HA processes without pytest plugins."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx


def _chat_sse_text(text: str) -> bytes:
    chunk = {
        "id": "chatcmpl-provider-wire-2",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "gpt-5.6",
        "choices": [
            {
                "index": 0,
                "delta": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
    }
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


def _raw_client(agent: Any) -> Any:
    """Unwrap integration instrumentation while leaving the real SDK intact."""
    client = agent._client
    while hasattr(client, "_delegate"):
        client = client._delegate
    return client


class _ScriptedWire:
    """Intercept only the SDK's outbound HTTP call and return wire-format replies."""

    def __init__(
        self, replies: list[bytes | httpx.AsyncByteStream | tuple[int, dict[str, Any]]]
    ) -> None:
        self._replies = list(replies)
        self.requests: list[dict[str, Any]] = []

    async def send(
        self, request: httpx.Request, *args: Any, **kwargs: Any
    ) -> httpx.Response:
        # A standalone child must let Core initialize its HTTP client alias first.
        import httpx

        del args, kwargs
        body = json.loads(request.content.decode())
        self.requests.append({"path": request.url.path, "body": body})
        index = len(self.requests) - 1
        assert index < len(self._replies), "Unexpected extra OpenAI SDK request"
        reply = self._replies[index]
        if isinstance(reply, tuple):
            status, payload = reply
            return httpx.Response(
                status,
                headers={"content-type": "application/json"},
                json=payload,
                request=request,
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            request=request,
            **(
                {"stream": reply}
                if isinstance(reply, httpx.AsyncByteStream)
                else {"content": reply}
            ),
        )


def _install_wire(monkeypatch: Any, agent: Any, replies: list[Any]) -> _ScriptedWire:
    wire = _ScriptedWire(replies)
    # This is deliberately below responses.create/chat.completions.create. The SDK
    # must still serialize the request, choose the endpoint and parse the SSE stream.
    monkeypatch.setattr(_raw_client(agent)._client, "send", wire.send)
    return wire


_ENTITY_ID = "light.provider_wire"
_TOOL_CALL_ID = "call-provider-wire"
_TOOL_ARGUMENTS = {
    "list": [
        {
            "domain": "light",
            "service": "turn_off",
            "service_data": {"entity_id": [_ENTITY_ID]},
        }
    ]
}


def _chat_sse_tool_call(
    call_id: str = _TOOL_CALL_ID,
    name: str = "execute_services",
    arguments: dict[str, Any] | None = None,
    *,
    raw_arguments: str | None = None,
) -> bytes:
    arguments = _TOOL_ARGUMENTS if arguments is None else arguments
    chunk = {
        "id": "chatcmpl-provider-wire-1",
        "object": "chat.completion.chunk",
        "created": 0,
        "model": "gpt-5.6",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": raw_arguments
                                if raw_arguments is not None
                                else json.dumps(arguments, separators=(",", ":")),
                            },
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
    }
    return f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode()


def _response_object(response_id: str, output: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "id": response_id,
        "object": "response",
        "created_at": 0,
        "status": "completed",
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "max_output_tokens": 500,
        "model": "gpt-5.6",
        "output": output,
        "parallel_tool_calls": True,
        "previous_response_id": None,
        "reasoning": {"effort": "medium", "summary": None},
        "store": False,
        "temperature": None,
        "text": {"format": {"type": "text"}},
        "tool_choice": "auto",
        "tools": [],
        "top_p": None,
        "truncation": "disabled",
        "usage": None,
    }


def _responses_sse_tool_call(
    call_id: str = _TOOL_CALL_ID,
    name: str = "execute_services",
    tool_arguments: dict[str, Any] | None = None,
    *,
    raw_arguments: str | None = None,
) -> bytes:
    arguments = (
        raw_arguments
        if raw_arguments is not None
        else json.dumps(
            _TOOL_ARGUMENTS if tool_arguments is None else tool_arguments,
            separators=(",", ":"),
        )
    )
    item = {
        "id": "fc-provider-wire",
        "type": "function_call",
        "call_id": call_id,
        "name": name,
        "arguments": arguments,
        "status": "completed",
    }
    events = [
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "arguments": "", "status": "in_progress"},
            "sequence_number": 0,
        },
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": item,
            "sequence_number": 1,
        },
        {
            "type": "response.completed",
            "response": _response_object("resp-provider-wire-1", [item]),
            "sequence_number": 2,
        },
    ]
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()


def _response_text_item(text: str) -> dict[str, Any]:
    return {
        "id": "msg-provider-wire",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [
            {
                "type": "output_text",
                "text": text,
                "annotations": [],
                "logprobs": [],
            }
        ],
    }


def _responses_sse_text(text: str) -> bytes:
    item = _response_text_item(text)
    events = [
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**item, "status": "in_progress", "content": []},
            "sequence_number": 0,
        },
        {
            "type": "response.output_text.delta",
            "content_index": 0,
            "delta": text,
            "item_id": item["id"],
            "logprobs": [],
            "output_index": 0,
            "sequence_number": 1,
        },
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": item,
            "sequence_number": 2,
        },
        {
            "type": "response.completed",
            "response": _response_object("resp-provider-wire-2", [item]),
            "sequence_number": 3,
        },
    ]
    return "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
