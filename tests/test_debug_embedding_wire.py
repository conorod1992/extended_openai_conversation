"""Verify embedding wire validation at the SDK/diagnostics boundary."""

import base64
import struct

import httpx
import openai
import pytest

from custom_components.extended_openai_conversation_responses import debug


@pytest.mark.parametrize(
    ("data", "error"),
    [
        (None, "invalid entries"),
        ([None], "invalid index"),
        ([{"index": True, "embedding": [0.25]}], "invalid index"),
        ([{"index": 0, "embedding": [True, 0.25]}], "components must be real numbers"),
        ([{"index": 0, "embedding": ["1.0"]}], "components must be real numbers"),
        ([{"index": 0, "embedding": [0, 0.25]}], None),
        (
            [
                {
                    "index": 0,
                    "embedding": base64.b64encode(struct.pack("=2f", 0, 0.25)).decode(),
                }
            ],
            None,
        ),
    ],
)
async def test_real_sdk_embedding_response_checks_wire_values(data, error):
    usage = {"prompt_tokens": 4, "total_tokens": 4}

    def provider(request):
        assert request.url.path == "/v1/embeddings"
        return httpx.Response(
            200, json={"data": data, "model": "fixture", "usage": usage}
        )

    manager = debug.DebugManager()
    trace = manager.begin(
        entry_id="provider",
        subentry_id="agent",
        user_input={},
        incoming_conversation_id=None,
    )
    async with openai.AsyncOpenAI(
        api_key="fixture",
        base_url="https://provider.invalid/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(provider)),
    ) as client:
        proxy = debug.DebugOpenAIClientProxy(client)
        attempt = debug.DebugProviderAttempt(purpose="memory")
        with debug._ACTIVE_DEBUG_TRACE.set(trace):
            if error is None:
                result = await attempt.create(
                    proxy.embeddings, model="fixture", input="hello"
                )
                assert result.data[0].embedding == [0, 0.25]
                attempt.finish()
            else:
                with pytest.raises(ValueError, match=error) as caught:
                    await attempt.create(
                        proxy.embeddings, model="fixture", input="hello"
                    )
                attempt.finish(caught.value)
        assert attempt.raw_embedding_usage == usage
        assert attempt.request.successful is (error is None)
    manager.finish(trace, successful=error is None)


async def test_sdk_authentication_error_keeps_dispatch_snapshot():
    def rejected(_request):
        return httpx.Response(401, json={"error": {"message": "Unauthorized"}})

    snapshot = ("provider", "credential-generation")
    async with openai.AsyncOpenAI(
        api_key="fixture",
        base_url="https://provider.invalid/v1",
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(rejected)),
    ) as client:
        proxy = debug.DebugOpenAIClientProxy(client, authentication_snapshot=snapshot)
        with pytest.raises(openai.AuthenticationError) as caught:
            await proxy.embeddings.create(model="fixture", input="hello")
    assert caught.value._eoai_authentication_snapshot == snapshot
