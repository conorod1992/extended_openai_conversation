"""SDK wire fixtures shared with independent HA processes without pytest plugins."""

from __future__ import annotations

import json
from typing import Any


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
