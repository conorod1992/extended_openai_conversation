"""Temporary manual verification of synthetic Astra traffic. No history writes."""
import asyncio
import json
from uuid import uuid4

import homeassistant  # noqa: F401  -- install the HA HTTP aliases first
import httpx
import openai

from ci import live_openai_acceptance as live
from custom_components.extended_openai_conversation_responses.prompt_cache import (
    PerformanceOpenAIClientProxy, PromptCacheContext, _PROMPT_CACHE_CONTEXT,
)

MODEL = "gpt-6.3-astra"
BODIES = []


async def observe(request):
    assert request.url.host == "api.openai.com"
    body = json.loads(request.content)
    assert body["stream"] is True and body["model"] == MODEL
    assert not {"temperature","top_p","max_tokens"} & body.keys()
    BODIES.append(body)


def options(route):
    return dict(live.build_provider_request_snapshot(
        dict(chat_model=MODEL,api_mode=route,reasoning_effort="low",max_tokens=256),{}
    ).api_kwargs)


async def chat(client, effort, tool):
    kwargs = options("chat_completions")
    assert kwargs["max_completion_tokens"] == 256
    # Probe outside the inherited allowlist without changing the product.
    if effort=="omitted":
        del kwargs["reasoning_effort"]
    else:
        kwargs["reasoning_effort"] = effort
    prompt = "Reply only OK."
    if tool:
        kwargs["tools"] = live.format_function_tools([live._synthetic_function_tool()], "chat_completions")
        prompt = 'Call eoai_live_probe once with mode summary, entity_ids [], include_attributes false. Do not write prose.'
    result = await client.chat.completions.create(messages=[dict(role="user",content=prompt)], **kwargs)
    assert BODIES[-1].get("reasoning_effort","omitted") == effort
    text = name = args = ""
    finish = None
    async with result:
        async for part in result:
            for choice in part.choices:
                text += choice.delta.content or ""
                finish = choice.finish_reason or finish
                for call in choice.delta.tool_calls or []:
                    assert call.index == 0
                    if call.function:
                        name += call.function.name or ""
                        args += call.function.arguments or ""
    if tool and finish=="tool_calls" and name=="eoai_live_probe" and json.loads(args)==dict(mode="summary",entity_ids=[],include_attributes=False):
        return "valid_call"
    if not tool and text.strip() and finish=="stop":
        return "text_ok"
    return "inconclusive_"+str(finish)


async def cache(client):
    prefix = "Answer only OK. Synthetic catalog "+uuid4().hex+"\n"+"".join(
        f"Item {i}: synthetic blue block in bin {i%13}.\n" for i in range(210)
    )
    key = "eoc-"+uuid4().hex
    proxy = PerformanceOpenAIClientProxy(client,direct_openai=True)
    results = []
    for index,state in enumerate(("off","on")):
        tail = f"Time: 2026-12-12T10:00:0{index}Z\nlight.synthetic: {state}"
        messages = live._messages("minimal","responses")
        messages[0]["content"] = prefix+tail
        messages[1]["content"] = "Reply only OK."
        token = _PROMPT_CACHE_CONTEXT.set(PromptCacheContext(prefix,key))
        try:
            stream = await proxy.responses.create(input=messages,**options("responses"))
        finally:
            _PROMPT_CACHE_CONTEXT.reset(token)
        body = BODIES[-1]
        assert body["prompt_cache_key"]==key and body["prompt_cache_options"]["mode"]=="explicit"
        assert body["input"][0]["role"]=="developer"
        assert body["input"][0]["content"]==[
            dict(type="input_text",text=prefix,prompt_cache_breakpoint={"mode":"explicit"}),
            dict(type="input_text",text=tail)]
        assert json.dumps(body).count("prompt_cache_breakpoint")==1
        async with stream:
            async for event in stream:
                if event.type=="response.completed":
                    u=event.response.usage
                    results.append(u.input_tokens_details.cached_tokens)
                    print("CACHE", index+1,"breakpoint verified, input",u.input_tokens,"cached",results[-1],flush=True)
        assert len(results)==index+1
        if not index:
            await asyncio.sleep(4)
    return results[1]>0


async def main():
    report={}
    async with openai.AsyncOpenAI(base_url="https://api.openai.com/v1",max_retries=0,timeout=60,
        http_client=httpx.AsyncClient(event_hooks={"request":[observe]})) as client:
        for effort in ("none","omitted","max","minimal"):
            for tool in ((False, True) if effort=="omitted" else (True,)):
                try:
                    outcome=await chat(client,effort,tool)
                except openai.BadRequestError as exc:
                    outcome=f"400 {exc.code} {exc.param} {exc.message[:360]}"
                except (openai.AuthenticationError,openai.RateLimitError):
                    raise SystemExit("Authentication or rate/quota restriction, inconclusive") from None
                except openai.APIError as exc:
                    outcome="inconclusive_"+type(exc).__name__
                print("CHAT",effort,"tool" if tool else "plain",outcome,flush=True)
                report[effort+str(tool)]=outcome
                if outcome.startswith("400"):
                    break
        assert all(b["max_completion_tokens"]==256 for b in BODIES)
        print("WIRE streamed max_completion_tokens",len(BODIES),flush=True)
        with open("live-openai-catalog-conformance-report.json","w") as file:
            json.dump(report,file)


if __name__=="__main__":
    asyncio.run(main())
